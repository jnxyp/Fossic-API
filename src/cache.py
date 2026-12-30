"""One manager publishes complete, pre-encoded response snapshots."""
import datetime
import json
import math
import threading
import time
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

from pydantic import TypeAdapter
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session

from config import CONFIG
from dao import ModDAO
from download_stats import DownloadStatsStore, active_tids, checked_count
from release_observations import observations, update_time
from db import get_session_sync
from models import ModInfoTypes, GameInfo, ModV2, GameV2, ReferenceCandidate, ModRating
from release_projection import project_v2, references
from mod_recommendation import calculate_recommendation_score, entry_score
from mod_index_time import observe_entry_index_times
from ratings import read_rating_snapshot
import log

logger = log.get_logger(__name__)
MODS = TypeAdapter(list[ModInfoTypes])
GAMES = TypeAdapter(list[GameInfo])
MODS_V2 = TypeAdapter(list[ModV2])
GAMES_V2 = TypeAdapter(list[GameV2])
REFERENCES = TypeAdapter(list[ReferenceCandidate])


def _encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(',', ':')).encode('utf-8')


@dataclass(frozen=True)
class Snapshot:
    responses: Mapping[str, bytes]
    count: int = 0
    last_updated: int = -1
    thread_count: int = 0
    entry_count: int = 0
    v1_only_count: int = 0
    isolated_count: int = 0


def _fetch_with_retries(fetch, session, name):
    for attempt in range(1, 4):
        try:
            if session is not None:
                return fetch(session)
            with get_session_sync() as s:
                return fetch(s)
        except SQLAlchemyError:
            if attempt < 3:
                logger.warning('刷新 %s 失败 (第 %s/3 次)，5s 后重试', name, attempt)
                time.sleep(5)
            else:
                logger.exception('刷新 %s 失败，保留旧快照', name)
        except Exception:
            logger.exception('刷新 %s 失败，保留旧快照', name)
            return None
    return None


class SnapshotCache:
    def __init__(self, stats_store: DownloadStatsStore | None = None):
        self.stats_store = stats_store if stats_store is not None else DownloadStatsStore(
            CONFIG['download_stats']['db_path'])
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._references = b'[]'
        self._snapshots = {
            'mods': Snapshot(MappingProxyType({
                'mods': b'[]', 'mods_all': b'[]', 'v2_mods': b'[]', 'v2_mods_all': b'[]', 'game_versions': b'[]',
                'mod_languages': b'{}', 'mod_categories': b'{}',
            })),
            'games': Snapshot(MappingProxyType({'games': b'[]', 'v2_games': b'[]'})),
        }

    def _collect(self, connection, dao, models, kind, now):
        releases = getattr(dao, 'releases', {})
        batch = observations(models, releases, kind)
        active = active_tids(connection, kind, batch, writing=True)
        batch = {tid: item for tid, item in batch.items() if tid in active}
        models = [m for m in models if m.thread_meta.tid in active]
        new_files = set()
        current = self.stats_store.apply_observations(connection, list(batch.values()),
                                                      kind=kind, now=now, new_files=new_files)
        # Even a malformed provider cannot publish a count we declined to observe.
        for model in models:
            for file in getattr(model, kind+'_releases') or []:
                if (model.thread_meta.tid, file.attachment_id) not in current:
                    file.download_count = None
                elif file.download_count > (1 << 53) - 1:
                    # Legacy every(isMod) only accepts nonnegative JS-safe integers.
                    file.download_count = None
        for tid in batch.keys() & releases.keys():
            for files in releases[tid].files.values():
                for file in files:
                    file.download_count = current.get((tid, file.attachment_id))
        keys = [(tid, key) for tid, item in batch.items() for key in item.entries]
        totals = self.stats_store.get_summaries(connection, list(batch), kind=kind,
                                               current=current, entries=keys)
        by_tid = {m.thread_meta.tid: m for m in models}
        indexed = {}
        if kind == 'mod':
            formal = [tid for tid, item in batch.items() if item.entries and
                      (by_tid[tid].thread_meta.fid if tid in by_tid else dao.threads[tid].fid)
                      not in CONFIG['fossic']['modding_fids']]
            indexed = observe_entry_index_times(connection,
                {tid: item.entries for tid, item in batch.items()}, formal, now=now)
        stats = {}
        for tid, key in keys:
            row = dict(totals['entries'][tid, key], tid=tid, entry_key=key, is_primary=key == 'main')
            stats[tid, key] = row
            if tid in releases:
                release = releases[tid]
                row['source'] = release.entries[key].get('source')
                row['update_at'] = update_time(connection, kind, tid, key, release, now, new_files)
                if (kind == 'mod' and key == 'main' and tid in by_tid and not release.supported_files(key)
                        and row['update_at'] is None):
                    row['update_at'] = by_tid[tid].mod_update_date
            elif kind == 'mod':
                row['source'] = by_tid[tid].mod_info_type.value
                row['update_at'] = by_tid[tid].mod_update_date
            if kind == 'mod':
                row['indexed_at'] = indexed[tid, key]
                if tid in releases:
                    row['recommendation_score'] = entry_score(row['total_count'], row['update_at'], now=now)
        return models, totals, stats

    @staticmethod
    def _report(totals, stats):
        # Internal shared snapshot for entry projections, never an HTTP write surface.
        # Isolated owners retain history but have no live metadata or recommendation.
        rows = list(stats.values())
        rows.extend(dict(counts, tid=tid, entry_key=key, is_primary=key == 'main', frozen=True)
                    for (tid, key), counts in totals['entries'].items() if (tid, key) not in stats)
        return _encode(dict(threads=totals['threads'], entries=rows,
                            unallocated=totals['unallocated']))

    def _publishable(self, kind, dao, models, responses, stats, ratings, now):
        works = project_v2(dao, stats, ratings, kind)
        if kind == 'mod':
            responses['v2_mods_all'] = MODS_V2.dump_json(works, exclude_unset=True, warnings='error')
            responses['v2_mods'] = MODS_V2.dump_json(
                [w for w in works if w.fid not in CONFIG['fossic']['modding_fids']],
                exclude_unset=True, warnings='error')
        else:
            responses['v2_games'] = GAMES_V2.dump_json(works, exclude_unset=True, warnings='error')
        # Serialized refreshes: the other section cannot change until this one is published.
        candidates = REFERENCES.dump_json(references(works), warnings='error')
        responses['candidates'] = candidates
        other = self.get_snapshot('games' if kind == 'mod' else 'mods').responses.get('candidates', b'[]')
        parts = (candidates, other) if kind == 'mod' else (other, candidates)
        responses['references'] = b'[' + b','.join(p[1:-1] for p in parts if p != b'[]') + b']'
        v1 = {m.thread_meta.tid for m in models}
        v2 = {w.tid for w in works}
        return Snapshot(MappingProxyType(responses), len(models), now, len(v1 | v2), len(works),
                        len(v1 - v2), len(getattr(dao, 'isolated', ())))

    def _fetch_mods(self, session: Session):
        dao = ModDAO(session)
        source_mods = MODS.validate_python(dao.get_all_mods())
        # Complete forum I/O before taking the statistics writer lock.
        metadata = {
            'game_versions': dao.get_game_versions(),
            'mod_languages': dao.get_mod_languages(),
            'mod_categories': dao.get_mod_categories(),
        }
        tids = {m.thread_meta.tid for m in source_mods} | set(getattr(dao, 'releases', {}))
        summaries = read_rating_snapshot(session, sorted(tids), getattr(dao, 'acl', None))
        ratings = {tid: ModRating(score=r['score'], count=r['rating_count']) for tid, r in summaries.items()}
        now = int(time.time())
        with self.stats_store.write_transaction() as connection:
            source_mods, totals, stats = self._collect(connection, dao, source_mods, 'mod', now)
            mods = []
            for mod in source_mods:
                tid = mod.thread_meta.tid
                summary = totals['threads'][tid]
                main = stats.get((tid, 'main'))
                rating = ratings.get(tid)
                # Legacy clients see only representable files. Their E includes omitted items.
                displayed = {r.attachment_id: r.download_count for r in mod.mod_releases or []
                             if r.download_count is not None}
                enriched = mod.__class__.model_validate({**mod.model_dump(),
                    # v1 clients reject null English names, including on original works.
                    'mod_name_en': mod.mod_name_en or '',
                    'mod_rating': rating,
                    'mod_indexed_at': main['indexed_at'] if main else None,
                    'mod_update_date': (main['update_at'] or -1) if main else mod.mod_update_date,
                    'mod_download_count': summary['total_count'],
                    'mod_excluded_download_count': checked_count(summary['total_count'] - sum(displayed.values()))})
                if main is None:
                    score = 0.0
                elif 'recommendation_score' in main:
                    score = main['recommendation_score']
                else:
                    score = main['recommendation_score'] = calculate_recommendation_score(enriched, now=now)
                if not math.isfinite(score) or score < 0:
                    raise ValueError('Invalid Mod recommendation score')
                mods.append(enriched.model_copy(update={'mod_recommendation_score': score}))
            responses = {
                'entry_stats': self._report(totals, stats),
                'mods_all': MODS.dump_json(mods, warnings='error'),
                'mods': MODS.dump_json([m for m in mods
                    if m.thread_meta.fid not in CONFIG['fossic']['modding_fids']], warnings='error'),
                **{key: _encode(value) for key, value in metadata.items()},
            }
            snapshot = self._publishable('mod', dao, mods, responses, stats, ratings, now)
        return snapshot

    def _fetch_games(self, session: Session):
        from game_releases import GameDAO
        dao = GameDAO(session)
        games = GAMES.validate_python(dao.get_all_games())
        now = int(time.time())
        if not games and not dao.releases:
            responses = {'games': b'[]', 'entry_stats': b'{"threads":{},"entries":[],"unallocated":{}}'}
            return self._publishable('game', dao, [], responses, {}, {}, now)
        with self.stats_store.write_transaction() as connection:
            games, totals, stats = self._collect(connection, dao, games, 'game', now)
            for game in games:
                tid = game.thread_meta.tid
                game.game_download_count = totals['threads'][tid]['total_count']
                displayed = {r.attachment_id: r.download_count for r in game.game_releases or []
                             if r.download_count is not None}
                game.game_excluded_download_count = checked_count(game.game_download_count - sum(displayed.values()))
            responses = {'games': GAMES.dump_json(games, warnings='error'),
                         'entry_stats': self._report(totals, stats)}
            snapshot = self._publishable('game', dao, games, responses, stats, {}, now)
        return snapshot

    def refresh(self, session: Session | None = None) -> dict[str, bool]:
        result = {}
        with self._refresh_lock:
            for name, fetch in (('mods', self._fetch_mods), ('games', self._fetch_games)):
                snapshot = _fetch_with_retries(fetch, session, name)
                result[name] = snapshot is not None
                if snapshot is not None:
                    with self._lock:
                        self._snapshots[name] = snapshot
                        self._references = snapshot.responses.get('references', self._references)
                    logger.info('SnapshotCache %s 刷新完成，共 %s 项', name, snapshot.count)
        return result

    def get_snapshot(self, name: str) -> Snapshot:
        with self._lock:
            return self._snapshots[name]

    def get_response(self, section: str, name: str) -> bytes:
        return self.get_snapshot(section).responses[name]

    def get_references(self) -> bytes:
        with self._lock:
            return self._references

    def get_status(self) -> dict:
        now = int(time.time())
        interval = CONFIG['cache']['mod_cache_time']
        with self._lock:
            snapshots = dict(self._snapshots)
        parts = {}
        for name, snapshot in snapshots.items():
            updated = snapshot.last_updated
            parts[name] = {
                'status': 'ok' if updated >= 0 and now - updated <= interval * 2 else 'expired',
                'count': snapshot.count,
                'thread_count': snapshot.thread_count,
                'entry_count': snapshot.entry_count,
                'v1_only_count': snapshot.v1_only_count,
                'isolated_count': snapshot.isolated_count,
                'last_updated': updated,
                'last_updated_iso': datetime.datetime.fromtimestamp(updated, tz=datetime.timezone.utc).isoformat()
                    if updated >= 0 else None,
            }
        return {
            'status': 'ok' if all(p['status'] == 'ok' for p in parts.values()) else 'expired',
            'refresh_interval_seconds': interval,
            **parts,
        }


snapshot_cache = SnapshotCache()
