"""Read game release metadata using the forum's saved schema."""
import re
from dao import BaseDAO, names
from models import GameRelease, GameInfo
from release_projection import game_v1
from mod_releases import decode_discuz_json
from utils import get_thread_url
import log

logger = log.get_logger(__name__)


def parse_game_releases(value: str | None, tid: int) -> list[GameRelease] | None:
    if value is None or isinstance(value, str) and not value.strip():
        return None
    try:
        entries = decode_discuz_json(value)
        if not isinstance(entries, list) or len(entries) > 200:
            raise ValueError('expected up to 200 release entries')
    except (TypeError, ValueError, RecursionError):
        logger.warning('帖子 %s gameReleaseInfoMapping 无法解析为发布数组', tid)
        return None
    releases, seen, rejected = [], set(), 0
    for entry in entries:
        try:
            if not isinstance(entry, dict) or set(entry) - {
                    'aid', 'isFullGame', 'gameVersion', 'platform', 'language',
                    'packageType', 'releaseVersion', 'displayName'}:
                raise ValueError('invalid entry keys')
            aid = entry.get('aid')
            if isinstance(aid, str) and re.fullmatch(r'[0-9]+', aid):
                aid = int(aid)
            if type(aid) is not int or not 0 < aid <= 4294967295 or aid in seen:
                raise ValueError('invalid or duplicate attachment ID')
            if type(entry.get('isFullGame')) is not bool:
                raise ValueError('expected a boolean')
            version, release_version = entry.get('gameVersion'), entry.get('releaseVersion')
            for value, limit in ((version, 64), (release_version, 128)):
                if not isinstance(value, str) or not value.strip() or len(value) > limit:
                    raise ValueError('invalid version')
            display = entry.get('displayName')
            if display is not None and (not isinstance(display, str) or len(display) > 200):
                raise ValueError('invalid display name')
            release = GameRelease(attachment_id=aid, is_full_game=entry['isFullGame'],
                game_version=version.strip(), release_version=release_version.strip(),
                platform=entry.get('platform'), language=entry.get('language'),
                package_type=entry.get('packageType'),
                display_name=(display.strip() or None) if display else None)
            release.model_dump_json().encode('utf-8')
            releases.append(release)
            seen.add(aid)
        except (TypeError, ValueError, UnicodeError):
            rejected += 1
    if rejected:
        logger.warning('帖子 %s gameReleaseInfoMapping 已过滤 %s/%s 个无效条目', tid, rejected, len(entries))
    return releases


class GameDAO(BaseDAO):
    def get_all_games(self) -> list[GameInfo]:
        self._load('game')
        games = {}
        for tid, fields in self.legacy.items():
            v = {key: value for key, (_, value) in fields.items()}
            try:
                games[tid] = GameInfo(thread_meta=self.meta[tid], game_publish_urls=[get_thread_url(tid)],
                    game_author_names=names(v.get('gameReleaseAuthor', '')),
                    game_release_name=v.get('gameReleaseName', '').strip() or None,
                    game_release_version=v.get('gameReleaseVersion', '').strip() or None,
                    game_allow_direct_download=self._grant(fields, 'gameAllowDirectDownload'),
                    game_releases=parse_game_releases(v.get('gameReleaseInfoMapping'), tid))
            except ValueError:
                self._isolate(tid, 'legacy game fields')
        self._populate(((tid, g.game_releases or [], g.game_allow_direct_download)
                        for tid, g in games.items()), 'game')
        for tid, release in self.releases.items():
            if 'main' not in release.entries:
                continue
            try:
                games[tid] = game_v1(self.meta[tid], release, self.members)
            except ValueError:
                self._isolate(tid, 'v1 game fields')
        return [games[tid] for tid in sorted(games, reverse=True)]
