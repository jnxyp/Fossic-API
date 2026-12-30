"""Persistent attachment contributions; only the snapshot refresh writes statistics."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
import os
import sqlite3
import tempfile
import time as clock

from mod_index_time import initialize_schema
import log

logger = log.get_logger(__name__)
MAX_COUNT = (1 << 63) - 1
BEIJING = timezone(timedelta(hours=8), name="Asia/Shanghai")
SCHEMA_VERSION = 1

SCHEMA = (
    """CREATE TABLE mod_download_totals (
        tid INTEGER PRIMARY KEY CHECK(tid > 0),
        total_download_count INTEGER NOT NULL DEFAULT 0
            CHECK(typeof(total_download_count) = 'integer' AND total_download_count >= 0),
        tracking_started_at INTEGER NOT NULL,
        last_observed_at INTEGER NOT NULL)""",
    """CREATE TABLE mod_download_attachments (
        tid INTEGER NOT NULL,
        attachment_id INTEGER NOT NULL CHECK(attachment_id > 0),
        game_version_id TEXT NOT NULL CHECK(length(game_version_id) > 0),
        game_version TEXT NOT NULL,
        counted_download_count INTEGER NOT NULL
            CHECK(typeof(counted_download_count) = 'integer' AND counted_download_count >= 0),
        first_observed_at INTEGER NOT NULL,
        last_observed_at INTEGER NOT NULL,
        PRIMARY KEY(tid, attachment_id),
        FOREIGN KEY(tid) REFERENCES mod_download_totals(tid))""",
    """CREATE TABLE mod_download_attachment_stats (
        tid INTEGER NOT NULL,
        attachment_id INTEGER NOT NULL,
        period_start INTEGER NOT NULL,
        period_end INTEGER NOT NULL CHECK(period_end > period_start),
        download_increment INTEGER NOT NULL
            CHECK(typeof(download_increment) = 'integer' AND download_increment >= 0),
        first_observed_at INTEGER NOT NULL,
        last_observed_at INTEGER NOT NULL,
        PRIMARY KEY(tid, attachment_id, period_start),
        FOREIGN KEY(tid, attachment_id)
            REFERENCES mod_download_attachments(tid, attachment_id))""",
    """CREATE INDEX idx_mod_download_attachments_version
        ON mod_download_attachments(tid, game_version_id)""",
    """CREATE INDEX idx_mod_download_stats_period
        ON mod_download_attachment_stats(tid, period_start)""",
)


KINDS = ('mod', 'game')


def initialize_extensions(connection):
    """Run inside the schema transaction, including when reopening a v1 database."""
    initialize_schema(connection)
    for statement in SCHEMA:
        connection.execute(statement.replace('mod_download_', 'game_download_')
                           .replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ')
                           .replace('CREATE INDEX ', 'CREATE INDEX IF NOT EXISTS '))
    for kind in KINDS:
        connection.execute(f"""CREATE TABLE IF NOT EXISTS {kind}_download_owners (
            tid INTEGER NOT NULL, attachment_id INTEGER NOT NULL, entry_key TEXT,
            state TEXT NOT NULL CHECK(state IN ('assigned','removed','ambiguous')),
            updated_at INTEGER NOT NULL, PRIMARY KEY(tid,attachment_id),
            CHECK((state='assigned') = (entry_key IS NOT NULL)),
            FOREIGN KEY(tid,attachment_id) REFERENCES {kind}_download_attachments(tid,attachment_id))""")
        connection.execute(f"""CREATE INDEX IF NOT EXISTS idx_{kind}_download_owner
            ON {kind}_download_owners(tid,entry_key)""")
    connection.execute("""INSERT INTO mod_download_owners
        SELECT tid, attachment_id, 'main', 'assigned', last_observed_at
        FROM mod_download_attachments WHERE true ON CONFLICT(tid,attachment_id) DO NOTHING""")
    connection.execute("""CREATE TABLE IF NOT EXISTS release_entry_updates (
        kind TEXT NOT NULL CHECK(kind IN ('mod','game')), tid INTEGER NOT NULL,
        entry_key TEXT NOT NULL, first_seen_at INTEGER NOT NULL, auto_update_at INTEGER,
        PRIMARY KEY(kind,tid,entry_key))""")
    connection.execute("""CREATE TABLE IF NOT EXISTS release_download_transfers (
        transfer_id TEXT PRIMARY KEY NOT NULL, tid INTEGER NOT NULL CHECK(tid>0),
        batch TEXT NOT NULL, token TEXT NOT NULL, source_kind TEXT NOT NULL,
        target_kind TEXT NOT NULL, source_revision INTEGER NOT NULL, target_revision INTEGER NOT NULL,
        phase TEXT NOT NULL CHECK(phase IN ('prepared','committed','aborted','reverse_prepared','reversed')),
        CHECK(source_kind IN ('mod','game') AND target_kind IN ('mod','game') AND source_kind<>target_kind),
        UNIQUE(batch,tid))""")
    connection.execute("""CREATE UNIQUE INDEX IF NOT EXISTS idx_release_active_transfer
        ON release_download_transfers(tid) WHERE phase NOT IN ('aborted','reversed')""")
    connection.execute("""CREATE TABLE IF NOT EXISTS release_download_transfer_items (
        transfer_id TEXT NOT NULL REFERENCES release_download_transfers(transfer_id),
        direction TEXT NOT NULL CHECK(direction IN ('forward','reverse')),
        attachment_id INTEGER NOT NULL CHECK(attachment_id>0),
        high_water INTEGER NOT NULL CHECK(high_water>=0), listed INTEGER NOT NULL CHECK(listed IN (0,1)),
        PRIMARY KEY(transfer_id,direction,attachment_id))""")


@dataclass(frozen=True)
class FileObservation:
    attachment_id: int
    download_count: int | None
    game_version_id: str
    game_version: str
    compatible: tuple[tuple[str, str], ...] = ()


@dataclass
class ThreadObservation:
    tid: int
    entries: dict[str, list[FileObservation]]
    ambiguous: set[int] = field(default_factory=set)
    # Invalid entries are not evidence that an owner has been removed.
    complete: bool = True


def active_tids(connection, kind, tids, *, writing=False):
    if kind not in KINDS:
        raise ValueError('Unknown download kind')
    active = set(tids)
    if writing:
        # A classification changed without #107 prepare: never bootstrap a second ledger.
        other = 'mod' if kind == 'game' else 'game'
        for (tid,) in connection.execute(f"""SELECT tid FROM {other}_download_totals t
                WHERE NOT EXISTS (SELECT 1 FROM release_download_transfers r
                WHERE r.tid=t.tid AND r.phase IN ('committed','reversed'))"""):
            if tid in active:
                logger.warning('缺少转区交接，暂停采集: tid=%s kind=%s', tid, kind)
                active.discard(tid)
    for tid, source, target, phase in connection.execute("""SELECT tid,source_kind,target_kind,phase
            FROM release_download_transfers WHERE phase NOT IN ('aborted','reversed')"""):
        owner = source if phase == 'prepared' else target
        if owner != kind or (writing and phase != 'committed'):
            active.discard(tid)
    # After rollback the archived target remains ineligible, even for late refreshes.
    for tid, target in connection.execute("""SELECT tid,target_kind FROM release_download_transfers t
            WHERE phase='reversed' AND NOT EXISTS (SELECT 1 FROM release_download_transfers n
            WHERE n.tid=t.tid AND n.phase NOT IN ('aborted','reversed'))"""):
        if target == kind:
            active.discard(tid)
    return active


def checked_count(value: int) -> int:
    if type(value) is not int or not 0 <= value <= MAX_COUNT:
        raise ValueError('Download contribution outside SQLite integer range')
    return value


def releases_by_attachment(releases: list[FileObservation]) -> dict[int, dict[str, FileObservation]]:
    """Keep version buckets separate from the unique count observation."""
    grouped: dict[int, dict[str, FileObservation]] = {}
    for release in releases:
        aid = release.attachment_id
        if type(aid) is not int or aid <= 0:
            raise ValueError('Invalid attachment ID')
        versions = grouped.setdefault(aid, {})
        if versions:
            previous = next(iter(versions.values())).download_count
            if type(previous) is not type(release.download_count) or previous != release.download_count:
                raise ValueError('Conflicting attachment count')
        compatible = getattr(release, 'compatible', ())
        for version, name in ((release.game_version_id, release.game_version), *compatible):
            if not version:
                raise ValueError('Missing attachment game version')
            if version in versions and versions[version].game_version != name:
                raise ValueError('Conflicting attachment version name')
            versions[version] = FileObservation(aid, release.download_count, version, name)
    return grouped


def get_stats_period(now: int) -> tuple[int, int]:
    """Initial policy: Beijing calendar day, represented as [start, end) UTC seconds."""
    date = datetime.fromtimestamp(now, BEIJING).date()
    start = datetime.combine(date, time(), tzinfo=BEIJING)
    return int(start.timestamp()), int((start + timedelta(days=1)).timestamp())


class DownloadStatsStore:
    def __init__(self, path: str | Path, *, timeout: float = 5.0):
        self.path = Path(path).resolve()
        self.timeout = timeout

    def _connect(self, *, create: bool = False) -> sqlite3.Connection:
        # Normal refreshes must not silently recreate a removed statistics file.
        uri = self.path.as_uri() + ('?mode=rwc' if create else '?mode=rw')
        connection = sqlite3.connect(uri, uri=True, timeout=self.timeout, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute('PRAGMA foreign_keys=ON')
            connection.execute('PRAGMA synchronous=FULL')
        except BaseException:
            connection.close()
            raise
        return connection

    def initialize(self) -> None:
        # Parent directory must be explicitly provisioned with the service UID/GID.
        with closing(self._connect(create=True)) as connection:
            version = connection.execute('PRAGMA user_version').fetchone()[0]
            if version not in (0, SCHEMA_VERSION):
                raise ValueError('Unsupported download statistics schema version')
            if connection.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                raise ValueError('Invalid download statistics database')
            if connection.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise ValueError('Download statistics require WAL mode')
            connection.execute('BEGIN IMMEDIATE')
            try:
                # Recheck under the writer lock before touching the schema.
                version = connection.execute('PRAGMA user_version').fetchone()[0]
                if version == 0:
                    if connection.execute(
                        "SELECT 1 FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' LIMIT 1"
                    ).fetchone():
                        raise ValueError('Refusing to initialize a nonempty unversioned database')
                    for statement in SCHEMA:
                        connection.execute(statement)
                    connection.execute(f'PRAGMA user_version={SCHEMA_VERSION}')
                elif version != SCHEMA_VERSION:
                    raise ValueError('Unsupported download statistics schema version')
                for table, columns in (
                    ('mod_download_totals', 'tid,total_download_count,tracking_started_at,last_observed_at'),
                    ('mod_download_attachments', 'tid,attachment_id,game_version_id,game_version,'
                        'counted_download_count,first_observed_at,last_observed_at'),
                    ('mod_download_attachment_stats', 'tid,attachment_id,period_start,period_end,'
                        'download_increment,first_observed_at,last_observed_at'),
                ):
                    connection.execute(f'SELECT {columns} FROM {table} LIMIT 0')
                initialize_extensions(connection)
                if connection.execute('PRAGMA foreign_key_check').fetchone():
                    raise ValueError('Invalid download statistics references')
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @contextmanager
    def write_transaction(self):
        with closing(self._connect()) as connection:
            if connection.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
                raise ValueError('Unsupported download statistics schema version')
            connection.execute('BEGIN IMMEDIATE')
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    @staticmethod
    def _rows(connection, table: str, tids: list[int]):
        # Table identifiers are internal constants, never request parameters.
        for start in range(0, len(tids), 400):
            batch = tids[start:start + 400]
            placeholders = ','.join('?' for _ in batch)
            yield from connection.execute(
                f'SELECT * FROM {table} WHERE tid IN ({placeholders})', batch)

    def apply_observations(self, connection, observations, *, now: int, kind=None, new_files=None):
        """One authoritative batch per kind. Legacy Mod callers receive per-tid R."""
        legacy = kind is None and (not observations or not isinstance(observations[0], ThreadObservation))
        if kind is None:
            kind = 'mod'
        if legacy:
            observations = [ThreadObservation(m.thread_meta.tid, {'main': m.mod_releases or []}, complete=False)
                            for m in observations]
        tids = [item.tid for item in observations]
        if len(set(tids)) != len(tids):
            raise ValueError('Duplicate Mod or game thread ID')
        if any(type(tid) is not int or not 0 < tid <= MAX_COUNT for tid in tids):
            raise ValueError('Invalid thread ID')
        if not connection.in_transaction:
            raise ValueError('Writer transaction required')
        active = active_tids(connection, kind, tids, writing=True)
        ledger = {(r['tid'], r['attachment_id']): r
                  for r in self._rows(connection, f'{kind}_download_attachments', tids)}
        current = {}
        period_start, period_end = get_stats_period(now)
        for item in observations:
            tid = item.tid
            if tid not in active:
                continue
            connection.execute(f"""INSERT INTO {kind}_download_totals
                (tid,total_download_count,tracking_started_at,last_observed_at) VALUES(?,0,?,?)
                ON CONFLICT(tid) DO UPDATE SET last_observed_at=excluded.last_observed_at""", (tid, now, now))
            total = connection.execute(f'SELECT total_download_count FROM {kind}_download_totals WHERE tid=?',
                                       (tid,)).fetchone()[0]
            claims = {}
            ambiguous = set(item.ambiguous)
            for key, files in item.entries.items():
                if not key:
                    raise ValueError('Missing entry key')
                for file in files:
                    if claims.setdefault(file.attachment_id, key) != key:
                        ambiguous.add(file.attachment_id)
            for aid in ambiguous:
                logger.warning('跨作品附件冲突，冻结: tid=%s aid=%s', tid, aid)
                connection.execute(f"""UPDATE {kind}_download_owners SET entry_key=NULL,
                    state='ambiguous',updated_at=? WHERE tid=? AND attachment_id=? AND state!='ambiguous'""",
                    (now, tid, aid))
            if item.complete:
                for aid, key in connection.execute(f"""SELECT attachment_id,entry_key
                        FROM {kind}_download_owners WHERE tid=? AND state='assigned'""", (tid,)).fetchall():
                    if key not in item.entries and aid not in claims:
                        connection.execute(f"""UPDATE {kind}_download_owners SET entry_key=NULL,
                            state='removed',updated_at=? WHERE tid=? AND attachment_id=?""", (now, tid, aid))
            files = [f for group in item.entries.values() for f in group if f.attachment_id not in ambiguous]
            grouped = {}
            for file in files:
                grouped.setdefault(file.attachment_id, []).append(file)
            for aid, candidates in grouped.items():
                try:
                    versions = releases_by_attachment(candidates)[aid]
                except ValueError:
                    if legacy:
                        raise
                    logger.warning('附件来源矛盾，暂停采集: tid=%s aid=%s', tid, aid)
                    continue
                key = claims[aid]
                previous = ledger.get((tid, aid))
                # Keep the existing bucket while compatible. New assignments must not
                # depend on release order; version IDs are opaque, not semantic versions.
                owner = previous['game_version_id'] if previous else None
                release = versions[owner if owner in versions else min(versions)]
                count = release.download_count
                if count is None or type(count) is not int or count < 0:
                    continue
                checked_count(count)
                current[tid, aid] = count
                if previous is None and new_files is not None:
                    new_files.add((tid, aid))
                old = previous['counted_download_count'] if previous else 0
                delta = max(0, count - old)
                total = checked_count(total + delta)
                if count < old:
                    logger.warning('附件计数回退，保留高水位: tid=%s aid=%s', tid, aid)
                connection.execute(f"""INSERT INTO {kind}_download_attachments
                    (tid,attachment_id,game_version_id,game_version,counted_download_count,
                     first_observed_at,last_observed_at) VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(tid,attachment_id) DO UPDATE SET
                        game_version_id=excluded.game_version_id,
                        game_version=excluded.game_version,
                        counted_download_count=excluded.counted_download_count,
                        last_observed_at=excluded.last_observed_at""",
                    (tid, aid, release.game_version_id, release.game_version, max(old, count), now, now))
                connection.execute(f"""INSERT INTO {kind}_download_owners VALUES(?,?,?,'assigned',?)
                    ON CONFLICT(tid,attachment_id) DO UPDATE SET
                    entry_key=excluded.entry_key,state='assigned',updated_at=excluded.updated_at
                    WHERE entry_key IS NOT excluded.entry_key""", (tid, aid, key, now))
                # Reject overlap, including same start with a changed end, rather than merging policies.
                if connection.execute(f"""SELECT 1 FROM {kind}_download_attachment_stats
                    WHERE tid=? AND attachment_id=? AND period_start < ? AND period_end > ?
                    AND NOT(period_start=? AND period_end=?) LIMIT 1""",
                    (tid, aid, period_end, period_start, period_start, period_end)).fetchone():
                    raise ValueError('Overlapping download statistics periods')
                connection.execute(f"""INSERT INTO {kind}_download_attachment_stats
                    (tid,attachment_id,period_start,period_end,download_increment,
                     first_observed_at,last_observed_at) VALUES(?,?,?,?,?,?,?)
                    ON CONFLICT(tid,attachment_id,period_start) DO UPDATE SET
                        download_increment=download_increment+excluded.download_increment,
                        last_observed_at=excluded.last_observed_at""",
                    (tid, aid, period_start, period_end, delta, now, now))
            connection.execute(f'UPDATE {kind}_download_totals SET total_download_count=? WHERE tid=?',
                               (total, tid))
        if legacy:
            displayed = dict.fromkeys(tids, 0)
            for (tid, aid), count in current.items():
                displayed[tid] += count
            return displayed
        return current

    def get_summaries(self, connection, tids=None, *, kind='mod', current=None, entries=(), archive=False):
        """Current counts are ephemeral: no source observation means all history is frozen."""
        if kind not in KINDS:
            raise ValueError('Unknown download kind')
        if tids is not None:
            tids = list(dict.fromkeys(tids))
        if tids is None:
            tids = [r[0] for r in connection.execute(f'SELECT tid FROM {kind}_download_totals')]
        active = set(tids) if archive else active_tids(connection, kind, tids)
        current = dict(current or {})
        totals = {r['tid']: checked_count(r['total_download_count'])
                  for r in self._rows(connection, f'{kind}_download_totals', list(active))}
        threads = {tid: [0, 0] for tid in totals}
        works = {key: [0, 0] for key in entries if key[0] in totals}
        unallocated = {tid: [0, 0] for tid in totals}
        for start in range(0, len(tids), 400):
            batch = tids[start:start + 400]
            placeholders = ','.join('?' for _ in batch)
            for tid, aid, high, state, key, history in connection.execute(f"""
                    SELECT a.tid,a.attachment_id,a.counted_download_count,o.state,o.entry_key,
                           SUM(s.download_increment)
                    FROM {kind}_download_attachments a
                    LEFT JOIN {kind}_download_owners o USING(tid,attachment_id)
                    LEFT JOIN {kind}_download_attachment_stats s USING(tid,attachment_id)
                    WHERE a.tid IN ({placeholders}) GROUP BY a.tid,a.attachment_id""", batch):
                if tid not in active:
                    continue
                count = checked_count(current.pop((tid, aid), 0))
                if history != high or state is None or count > high or (key is None and count):
                    raise ValueError('Attachment contributions do not reconcile')
                work = works.setdefault((tid, key), [0, 0]) if key is not None else unallocated[tid]
                for bucket in (work, threads[tid]):
                    bucket[0] += count
                    bucket[1] += high
        if current:
            raise ValueError('Unknown current attachment')
        grouped = {tid: counts[1] for tid, counts in unallocated.items()}
        for (tid, key), (_, high) in works.items():
            grouped[tid] += high
        for tid, total in totals.items():
            if total != grouped[tid] or total != threads[tid][1]:
                raise ValueError('Download statistics totals do not reconcile')

        def summarize(groups):
            return {key: dict(current_count=r, excluded_count=checked_count(t-r), total_count=t)
                    for key, (r, t) in groups.items()}
        return dict(threads=summarize(threads), entries=summarize(works), unallocated=summarize(unallocated))

    def get_mod_summaries(self, connection, tids: list[int]) -> dict[int, dict]:
        totals = {tid: row['total_count'] for tid, row in
                  self.get_summaries(connection, tids)['threads'].items()}
        tids = list(totals)
        versions = {tid: {} for tid in totals}
        names = {}
        for row in self._rows(connection, 'mod_download_attachments', tids):
            key = (row['tid'], row['game_version_id'])
            if key not in names or row['last_observed_at'] > names[key][0]:
                names[key] = (row['last_observed_at'], row['game_version'])
            grouped = versions[row['tid']]
            version = grouped.setdefault(row['game_version_id'], {
                'game_version_id': row['game_version_id'], 'game_version': row['game_version'],
                'download_count': 0})
            version['download_count'] = checked_count(
                version['download_count'] + row['counted_download_count'])
        result = {}
        for tid, total in totals.items():
            items = [dict(versions[tid][key], game_version=names[(tid, key)][1])
                     for key in sorted(versions[tid])]
            if total != sum(item['download_count'] for item in items):
                raise ValueError('Download statistics totals do not reconcile')
            result[tid] = {'mod_download_count': total,
                          'mod_download_counts_by_game_version': items}
        return result

    def backup_to(self, destination: str | Path) -> None:
        """Create a validated, single-file backup; replace an older backup only on success."""
        target = Path(destination).resolve()
        if target == self.path:
            raise ValueError('Backup destination must differ from the live database')
        if target.exists() and self.path.exists() and os.path.samefile(target, self.path):
            raise ValueError('Backup destination aliases the live database')
        # Never replace a live SQLite destination with outstanding journal sidecars.
        if any(Path(str(target) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise ValueError('Backup destination has SQLite journal sidecars')
        fd, name = tempfile.mkstemp(prefix=target.name + '.', suffix='.tmp', dir=target.parent)
        os.close(fd)
        temporary = Path(name)
        try:
            deadline = clock.monotonic() + 120
            def progress(status, remaining, total):
                if clock.monotonic() > deadline:
                    raise TimeoutError('Download statistics backup timed out')
            with closing(sqlite3.connect(self.path.as_uri() + '?mode=ro', uri=True,
                                        timeout=self.timeout)) as source:
                if source.execute('PRAGMA user_version').fetchone()[0] != SCHEMA_VERSION:
                    raise ValueError('Unsupported download statistics schema version')
                with closing(sqlite3.connect(temporary)) as output:
                    source.backup(output, pages=128, progress=progress, sleep=0.1)
                    if output.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                        raise ValueError('Download statistics backup failed validation')
                    if output.execute('PRAGMA foreign_key_check').fetchone():
                        raise ValueError('Download statistics backup has invalid references')
                    output.row_factory = sqlite3.Row
                    for kind in KINDS:
                        self.get_summaries(output, kind=kind, archive=True)
            with temporary.open('rb+') as handle:
                os.fsync(handle.fileno())
            os.replace(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


if __name__ == '__main__':
    import argparse
    parser = argparse.ArgumentParser(description='Consistent download statistics backup (no API calls)')
    parser.add_argument('--source', required=True, help='Existing live SQLite database')
    parser.add_argument('--backup', required=True, help='Backup path; parent must already exist')
    args = parser.parse_args()
    DownloadStatsStore(args.source).backup_to(args.backup)
