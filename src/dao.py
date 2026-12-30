"""Read a public release snapshot. Never combine fields from different EAV generations."""
import time
from collections import defaultdict

from sqlmodel import Session, select, col

from attachments import first_posts, populate_attachment_metadata
from config import CONFIG
from guest_acl import guest_acl, public_option
import log
from models import ThreadFeaturedLevel, ThreadMeta
from mod_ai_declaration import parse_mod_ai_declaration
from mod_releases import parse_mod_releases, legacy_dependencies
from release_observations import load_releases, member_names
from release_projection import mod_v1
from tables import ForumThread, ForumTypeOption, ForumTypeOptionVar, ForumTypeVar
from utils import date_string_to_timestamp, get_thread_url

logger = log.get_logger(__name__)

MOD_FIELDS = {'modID', 'modReleaseVersion', 'modShortDes', 'modType', 'modVersion', 'modLanguage',
              'modName_cn', 'modName_en', 'modAuthor', 'modTranslator', 'modSafeRm', 'modPublishSite',
              'modDependency', 'modDependencyNames', 'modConflict', 'modAiDeclaration', 'modUpdateDate'}
GAME_FIELDS = {'gameReleaseAuthor', 'gameReleaseName', 'gameReleaseVersion'}


def names(value):
    return list(dict.fromkeys(x.strip() for x in value.split(',') if x.strip()))


class BaseDAO:
    def __init__(self, session: Session):
        self.session = session
        self.acl = None
        self.threads = {}
        self.meta = {}
        self.isolated = set()
        self.posts = {}
        self.legacy = {}
        self.releases = {}

    def _load(self, kind):
        game = kind == 'game'
        cfg = CONFIG['fossic']
        fids = cfg['game_fids'] if game else cfg['mod_fids'] | cfg['modding_fids']
        fields = (GAME_FIELDS if game else MOD_FIELDS) | {'releaseData'}
        if not cfg['release_data_only']:
            fields.update(('gameReleaseInfoMapping', 'gameAllowDirectDownload') if game else
                          ('modReleaseFilesMapping', 'modAllowDirectDownload'))
        statement = (select(ForumThread, ForumTypeOption, ForumTypeOptionVar, ForumTypeVar.available)
            .join(ForumTypeOptionVar, col(ForumTypeOptionVar.tid) == col(ForumThread.tid))
            .join(ForumTypeOption, col(ForumTypeOption.optionid) == col(ForumTypeOptionVar.optionid))
            .outerjoin(ForumTypeVar, (col(ForumTypeVar.optionid) == col(ForumTypeOptionVar.optionid)) &
                       (col(ForumTypeVar.sortid) == col(ForumThread.sortid)))
            .where(col(ForumThread.sortid).in_([9] if game else [1, 2, 3]),
                   col(ForumThread.sortid) == col(ForumTypeOptionVar.sortid),
                   col(ForumThread.fid) == col(ForumTypeOptionVar.fid),
                   col(ForumThread.displayorder) >= 0, col(ForumThread.fid).in_(fids),
                   col(ForumTypeOption.identifier).in_(fields))
            .order_by(col(ForumThread.tid).desc()))
        if cfg['release_data_only']:
            statement = statement.where(col(ForumTypeOption.optionid).notin_([42, 45]))
        rows = self.session.exec(statement).all()
        self.acl = guest_acl(self.session) if rows else None
        threads = {t.tid: t for t, _, _, _ in rows}
        self.threads = {tid: t for tid, t in threads.items()
                        if self.acl.allows(t.fid, t.readperm, t.price, t.special)
                        and t.sortid in self.acl.forums[t.fid]['sorts']}
        self.posts = first_posts(self.session, {tid: (t.fid, t.posttableid) for tid, t in self.threads.items()})
        self.meta, self.isolated, self.legacy = {}, set(), {}
        for tid, t in self.threads.items():
            if not self.posts.get(tid):
                continue
            try:
                self.meta[tid] = ThreadMeta(tid=tid, title=t.subject, fid=t.fid,
                    uid=0 if self.posts[tid].anonymous else t.authorid,
                    views=t.views, featured_level=ThreadFeaturedLevel.from_digest(t.digest))
            except ValueError:
                self._isolate(tid, 'thread metadata')
        now = int(time.time())
        public = defaultdict(dict)
        ambiguous_legacy = set()
        for t, option, row, available in rows:
            if t.tid not in self.meta:
                continue
            key = option.identifier
            if available != 1 or not public_option(option, row, now):
                # A protected declaration cannot turn an old grant back on.
                if key == 'releaseData':
                    self._isolate(t.tid, 'restricted releaseData')
                continue
            if key in public[t.tid]:
                if key == 'releaseData':
                    self._isolate(t.tid, 'ambiguous releaseData')
                else:
                    ambiguous_legacy.add(t.tid)
            public[t.tid][key] = (option, row.value)
        sources = {}
        for tid, values in public.items():
            if tid in self.isolated:
                continue
            stored = values.get('releaseData', (None, ''))[1]
            if stored != '':
                sources[tid] = (self.threads[tid], stored)
            elif tid in ambiguous_legacy:
                self._isolate(tid, 'ambiguous legacy field')
            else:
                self.legacy[tid] = values
        self.releases = load_releases(sources, kind)
        self.isolated.update(tid for tid, r in self.releases.items() if not r.complete or r.conflicts)
        self.members = member_names(self.session, self.releases)

    def _populate(self, legacy, kind):
        groups = [(tid, files, release.entries[key]['allowDirectDownload'])
                  for tid, release in self.releases.items() for key, files in release.files.items()]
        groups.extend(legacy)
        if self.acl:
            groups = [(tid, files, grant and self.acl.allows_link(self.threads[tid]))
                      for tid, files, grant in groups]
        populate_attachment_metadata(self.session, groups, kind + 'download', self.posts or None)

    def _isolate(self, tid, reason):
        self.isolated.add(tid)
        logger.warning('帖子 %s 已隔离: %s', tid, reason)

    @staticmethod
    def _grant(fields, key):
        if key not in fields:
            return False
        option, value = fields[key]
        try:
            return ForumTypeOption.extract_choices_from_rules(option.rules).get(value) == '是'
        except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
            logger.warning('选项 %s 的 choices 无效，默认关闭直链', option.optionid)
            return False


class ModDAO(BaseDAO):
    def get_game_versions(self) -> list[str]:
        if not hasattr(self, '_version_labels'):
            self._version_labels = ForumTypeOption.get_game_versions(self.session)
        return list(self._version_labels.values())

    def get_mod_languages(self) -> dict[str, str]:
        return ForumTypeOption.get_mod_languages(self.session)

    def get_mod_categories(self) -> dict[str, str]:
        return ForumTypeOption.get_mod_types(self.session)

    def get_mod_dependencies(self) -> dict[str, str]:
        return ForumTypeOption.get_mod_dependencies(self.session)

    def get_all_mods(self):
        self._load('mod')
        self._version_labels = versions = ForumTypeOption.get_game_versions(self.session)
        labels = self.get_mod_dependencies()
        safe = ForumTypeOption.get_mod_safe_rm(self.session)
        self.legacy_dependencies = {}
        mods = []
        for tid, fields in self.legacy.items():
            t = self.threads[tid]
            v = {key: value for key, (_, value) in fields.items()}
            try:
                date = date_string_to_timestamp(v.get('modUpdateDate', '').replace('/', '-').replace('.', '-'))
            except (ValueError, OverflowError, OSError):
                date = -1
            files = parse_mod_releases(v.get('modReleaseFilesMapping'), versions, tid)
            deps, repair = legacy_dependencies(v.get('modDependency'), v.get('modDependencyNames', ''))
            self.legacy_dependencies[tid] = deps, repair
            urls = [get_thread_url(tid)]
            if v.get('modPublishSite'):
                urls.append(v['modPublishSite'])
            try:
                if not v.get('modID') or v.get('modSafeRm') not in safe:
                    raise ValueError('missing legacy fields')
                mods.append(mod_v1(t, self.meta[tid], dict(
                    mod_id=v['modID'], mod_name_cn=v['modName_cn'].strip().replace('\\', ''),
                    mod_name_en=v.get('modName_en', '').strip().replace('\\', ''),
                    mod_category=v['modType'], mod_short_description=v['modShortDes'],
                    mod_language=v.get('modLanguage') or 'other', mod_version=v['modReleaseVersion'],
                    mod_game_versions=sorted({versions[k] for k in v.get('modVersion','').split() if k in versions}),
                    mod_author_names=sorted(names(v.get('modAuthor', ''))),
                    mod_translator_names=sorted(names(v.get('modTranslator', ''))),
                    mod_dependency_names=sorted({r['text'] if 'text' in r else labels.get(r['refId'], r['refId'])
                                                 for r in deps or []}),
                    mod_conflict_names=[x.strip() for x in v.get('modConflict','').splitlines()
                                        if x.strip() not in {'', '无', '无冲突', '未知'}],
                    mod_safe_remove=safe[v['modSafeRm']] == '是', mod_releases=files,
                    mod_update_date=date if files or date > 0 else t.dateline or -1,
                    mod_allow_direct_download=self._grant(fields, 'modAllowDirectDownload'),
                    mod_publish_urls=urls, mod_ai_declaration=parse_mod_ai_declaration(v.get('modAiDeclaration'), tid))))
            except (KeyError, ValueError):
                self._isolate(tid, 'legacy Mod fields')
        self.populate_download_counts(mods)
        for tid, release in self.releases.items():
            if 'main' not in release.entries:
                continue
            try:
                mods.append(mod_v1(self.threads[tid], self.meta[tid], release, self.members))
            except ValueError:
                self._isolate(tid, 'v1 Mod fields')
        return sorted(mods, key=lambda m: (m.mod_id, m.thread_meta.tid))

    def populate_download_counts(self, mods):
        self._populate(((m.thread_meta.tid, m.mod_releases or [], m.mod_allow_direct_download) for m in mods), 'mod')
