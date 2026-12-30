"""Normalize releaseData once, before projecting any legacy list or filtering files."""
from dataclasses import dataclass
from collections import defaultdict
from sqlalchemy import select

from attachments import populate_attachment_metadata
from download_stats import FileObservation, ThreadObservation
from models import ModRelease, GameRelease
from release_data import VERSIONS, ReleaseDataError, project_entries
from tables import MEMBER
from utils import date_string_to_timestamp
import log

logger = log.get_logger(__name__)


@dataclass
class ReleaseFile:
    attachment_id: int
    versions: list[str]
    data: dict
    download_count: int | None = None
    file_name: str | None = None
    file_size: int | None = None
    uploaded_at: int | None = None
    download_url: str | None = None

    def observation(self):
        version, *others = self.versions
        return FileObservation(self.attachment_id, self.download_count, version, VERSIONS[version],
                               tuple((v, VERSIONS[v]) for v in others))

    def metadata(self):
        return dict(attachment_id=self.attachment_id, download_count=self.download_count,
                    file_name=self.file_name, file_size=self.file_size, uploaded_at=self.uploaded_at,
                    download_url=self.download_url, display_name=self.data.get('displayName'))


@dataclass
class ReleaseThread:
    entries: dict[str, dict]
    files: dict[str, list[ReleaseFile]]
    conflicts: set[int]
    complete: bool

    def observation(self, tid):
        return ThreadObservation(tid, {
            key: [f.observation() for f in files]
            for key, files in self.files.items()}, self.conflicts, self.complete)

    def mod_main(self):
        return [ModRelease(**f.metadata(), game_version_id=v, game_version=VERSIONS[v],
                           mod_version=f.data['version'])
                for f in self.files['main'] if not f.data['hidden'] for v in f.versions]

    def game_main(self):
        for f in self.files['main']:
            platforms = {env['platform'] for env in f.data['compatibilities']}
            if f.data['hidden'] or len(platforms) != 1 or len(f.versions) != 1:
                continue
            platform = next(iter(platforms))
            if (platform not in ('windows', 'linux', 'macos', 'universal')
                    or f.data['language'] not in ('zh-Hans', 'zh-Hant', 'en', 'other')):
                continue
            yield GameRelease(**f.metadata(), game_version=VERSIONS[f.versions[0]],
                is_full_game=f.data['purpose'] == 'full', release_version=f.data['version'],
                language=f.data['language'], platform=platform,
                package_type={'zip': 'zip', 'sfx': 'self_extracting'}.get(f.data['format'], 'other'))


def load_releases(session, rows, kind):
    sources = defaultdict(list)
    for thread, option, row in rows:
        if option.identifier == 'releaseData':
            sources[thread.tid].append((thread, row.value))
    result = {}
    groups = []
    for tid, values in sources.items():
        thread, stored = values[0]
        if len(values) == 1 and stored == '':
            continue
        try:
            if len(values) != 1:
                raise ReleaseDataError('duplicate releaseData')
            entries, conflicts, complete = project_entries(stored, thread.sortid)
        except ReleaseDataError as exc:
            logger.warning('帖子 %s 统计隔离: %s', tid, exc)
            entries, conflicts, complete = [], set(), False
        if not complete:
            logger.warning('帖子 %s 含无效作品，保留未观测归属', tid)
        release = ReleaseThread({}, {}, conflicts, complete)
        result[tid] = release
        for entry in entries:
            key = entry['entryKey']
            release.entries[key] = entry
            files = release.files[key] = []
            for file in entry['files']:
                if file['aid'] in conflicts:
                    continue
                versions = (sorted({c['gameVersion'] for c in file['compatibilities']})
                            if kind == 'game' else file['gameVersions'])
                files.append(ReleaseFile(file['aid'], versions, file))
            groups.append((tid, files, entry['allowDirectDownload']))
    populate_attachment_metadata(session, groups, kind+'download')
    return result


def member_names(session, releases):
    ids = sorted({p['uid'] for release in releases.values() for entry in release.entries.values()
                  for p in entry['authors'] + entry['translators'] if 'uid' in p})
    names = {}
    for start in range(0, len(ids), 500):
        query = select(MEMBER.c.uid, MEMBER.c.username, MEMBER.c.status).where(
            MEMBER.c.uid.in_(ids[start:start+500]))
        for uid, name, status in session.execute(query):
            if status == 0 and name:
                names[uid] = name
    return names


def display_names(people, names):
    return [p['text'] if 'text' in p else names.get(p['uid'], f"用户已不可用（UID {p['uid']}）")
            for p in people]


def observations(models, releases, kind):
    batch = {tid: release.observation(tid) for tid, release in releases.items()}
    for model in models:
        tid = model.thread_meta.tid
        if tid in batch:
            continue
        files = getattr(model, kind+'_releases') or []
        batch[tid] = ThreadObservation(tid, {'main': [FileObservation(
            f.attachment_id, f.download_count, getattr(f, 'game_version_id', f.game_version),
            f.game_version) for f in files]}, complete=False)
    return batch


def update_time(db, kind, tid, key, release, now, new_files):
    """Keep the migration baseline stable even if files disappear or move between entries."""
    entry = release.entries[key]
    declared = date_string_to_timestamp(entry['updateDate']) if 'updateDate' in entry else None
    newest = max((f.uploaded_at for f in release.files[key] if f.uploaded_at), default=None)
    uploaded = max((f.uploaded_at for f in release.files[key] if f.uploaded_at and
                    (tid, f.attachment_id) in new_files), default=None)
    manual = entry['updateMode'] == 'manual'
    baseline = newest if manual or declared is None else declared
    db.execute('''INSERT INTO release_entry_updates VALUES(?,?,?,?,?)
        ON CONFLICT(kind,tid,entry_key) DO UPDATE SET auto_update_at=?
        WHERE ? > first_seen_at AND (auto_update_at IS NULL OR ? > auto_update_at)''',
        (kind, tid, key, now, baseline, uploaded, uploaded, uploaded))
    if manual:
        return declared
    return db.execute('''SELECT auto_update_at FROM release_entry_updates
        WHERE kind=? AND tid=? AND entry_key=?''', (kind, tid, key)).fetchone()[0]
