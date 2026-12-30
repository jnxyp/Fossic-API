import time
from collections import defaultdict

from sqlmodel import Session, select, col

from config import CONFIG
from db import get_session_sync
import log
from models import ModInfoOriginal, ModInfoReposted, ModInfoTranslated, ModInfoType, ModInfoTypes, ThreadFeaturedLevel
from release_data import VERSIONS
from release_observations import load_releases, member_names, display_names
from mod_releases import parse_mod_releases
from mod_ai_declaration import parse_mod_ai_declaration, is_public_ai_option
from tables import ForumThread, ForumTypeOption, ForumTypeOptionVar, ForumAttachment
from utils import date_string_to_timestamp, get_thread_url

logger = log.setup_custom_logger(__name__)

FIDS = CONFIG["fossic"]["mod_fids"] | CONFIG["fossic"]["modding_fids"]

class BaseDAO:
    def __init__(self, session: Session):
        self.session = session


class ModDAO(BaseDAO):
    mod_info_identifier_mapping = {
        "modID": "mod_id",
        "modReleaseVersion": "mod_version",
        "modShortDes": "mod_short_description",
        "modType": "mod_category",
    }

    def get_game_versions(self) -> list[str]:
        game_versions = ForumTypeOption.get_game_versions(self.session)
        return list(game_versions.values())

    def get_mod_languages(self) -> dict[str, str]:
        return ForumTypeOption.get_mod_languages(self.session)

    def get_mod_categories(self) -> dict[str, str]:
        return ForumTypeOption.get_mod_types(self.session)
    
    def get_mod_dependencies(self) -> dict[str, str]:
        return ForumTypeOption.get_mod_dependencies(self.session)

    def get_all_mods(self) -> list[ModInfoTypes]:
        # Fetch option values from the database
        game_versions = ForumTypeOption.get_game_versions(self.session)
        mod_dependencies = ForumTypeOption.get_mod_dependencies(self.session)
        mod_safe_rm = ForumTypeOption.get_mod_safe_rm(self.session)

        statement = (select(ForumTypeOption, ForumTypeOptionVar, ForumThread)
                     .join(ForumTypeOptionVar, col(ForumTypeOption.optionid) == col(ForumTypeOptionVar.optionid))
                     .where(col(ForumTypeOptionVar.sortid).in_([1, 2, 3]))
                     .join(ForumThread, col(ForumThread.tid) == col(ForumTypeOptionVar.tid))
                     .where(col(ForumThread.sortid) == col(ForumTypeOptionVar.sortid))
                     .where(col(ForumThread.fid) == col(ForumTypeOptionVar.fid))
                     .where(col(ForumThread.displayorder) >= 0)
                     .where(col(ForumThread.fid).in_(FIDS))
                     .order_by(col(ForumTypeOptionVar.tid).desc()))

        if CONFIG['fossic']['release_data_only']:
            statement = statement.where(col(ForumTypeOption.identifier).notin_(
                ['modReleaseFilesMapping', 'modAllowDirectDownload']))
        results = self.session.exec(statement).all()

        # Select the source before processing any legacy rows, regardless of SQL ordering.
        self.releases = load_releases(self.session,
            ((thread, option, row) for option, row, thread in results), 'mod')
        names = member_names(self.session, self.releases)
        self.threads = {thread.tid: thread for _, _, thread in results}
        mod_info = defaultdict(dict)  # {tid: dict(ModInfo)}
        direct_download_choices = {}
        now = int(time.time())

        for option, option_var, thread in results:
            identifier = option.identifier
            value = option_var.value
            tid = option_var.tid

            # Parse ThreadMeta
            if "thread_meta" not in mod_info[tid]:
                mod_info[tid]["thread_meta"] = {
                    "tid": tid,
                    "title": thread.subject,
                    "uid": thread.authorid,
                    "fid": thread.fid,
                    "featured_level": ThreadFeaturedLevel.from_digest(thread.digest),
                    "views": thread.views,
                }

            # Parse AdminNotes
            if "admin_notes" not in mod_info[tid]:
                mod_info[tid]["admin_notes"] = {}
            if identifier == "modIndexComment":
                mod_info[tid]["admin_notes"]["mod_index_comment"] = value
                continue
            if identifier == "adminThreadComment":
                mod_info[tid]["admin_notes"]["thread_comment"] = value
                continue

            # Parse ModInfo
            if "mod_info_type" not in mod_info[tid]:
                mod_info[tid]["mod_info_type"] = ModInfoType.from_sortid(
                    option_var.sortid)
            if "mod_publish_urls" not in mod_info[tid]:
                mod_info[tid]["mod_publish_urls"] = [get_thread_url(tid)]

            if identifier in self.mod_info_identifier_mapping:
                mod_info[tid][self.mod_info_identifier_mapping[identifier]] = value
                continue

            if identifier == "modAiDeclaration":
                if (option_var.sortid == thread.sortid and option_var.fid == thread.fid
                        and is_public_ai_option(option, option_var, now)):
                    mod_info[tid]["mod_ai_declaration"] = parse_mod_ai_declaration(value, tid)
                continue
            if tid in self.releases and identifier in ('modReleaseFilesMapping', 'modAllowDirectDownload'):
                continue
            if identifier == "modReleaseFilesMapping":
                mod_info[tid]["mod_releases"] = parse_mod_releases(value, game_versions, tid)
                continue
            if identifier == "modAllowDirectDownload":
                if option.optionid not in direct_download_choices:
                    try:
                        direct_download_choices[option.optionid] = ForumTypeOption.extract_choices_from_rules(option.rules)
                    except (ValueError, TypeError, KeyError, AttributeError):
                        logger.warning("modAllowDirectDownload 选项 %s 的 choices 无法解析，默认不允许直链", option.optionid)
                        direct_download_choices[option.optionid] = {}
                choices = direct_download_choices[option.optionid]
                mod_info[tid]["mod_allow_direct_download"] = choices.get(value) == "是"
                continue

            if identifier == "modName_cn":
                mod_info[tid]["mod_name_cn"] = value.strip().replace("\\", "")
                continue
            if identifier == "modName_en":
                mod_info[tid]["mod_name_en"] = value.strip().replace("\\", "")
                continue
            if identifier == "modAuthor":
                mod_info[tid].setdefault("mod_author_names", set())
                names = set()
                for name in value.split(","):
                    stripped_name = name.strip()
                    if stripped_name:
                        names.add(stripped_name)
                mod_info[tid]["mod_author_names"] |= names
                continue
            if identifier == "modTranslator":
                mod_info[tid].setdefault("mod_translator_names", set())
                names = set()
                for name in value.split(","):
                    stripped_name = name.strip()
                    if stripped_name:
                        names.add(stripped_name)
                mod_info[tid]["mod_translator_names"] |= names
                continue
            if identifier == "modDependency":
                mod_info[tid].setdefault("mod_dependency_names", set())
                mod_names = set()
                for dependency_id in value.split():
                    if dependency_id in mod_dependencies:
                        name = mod_dependencies[dependency_id]
                        if name != "其它":
                            mod_names.add(name)
                mod_info[tid]["mod_dependency_names"] |= mod_names
                continue
            if identifier == "modDependencyNames":
                mod_info[tid].setdefault("mod_dependency_names", set())
                mod_names = set()
                for name in value.split("\n"):
                    stripped_name = name.strip()
                    if stripped_name and stripped_name not in {"无", "无依赖", "未知"}:
                        mod_names.add(stripped_name)
                mod_info[tid]["mod_dependency_names"] |= mod_names
                continue
            if identifier == "modConflict":
                mod_info[tid].setdefault("mod_conflict_names", set())
                mod_names = set()
                for name in value.split("\n"):
                    stripped_name = name.strip()
                    if stripped_name and stripped_name not in {"无", "无冲突", "未知"}:
                        mod_names.add(stripped_name)
                mod_info[tid]["mod_conflict_names"] |= mod_names
                continue
            if identifier == "modVersion":
                mod_info[tid].setdefault("mod_game_versions", set())
                versions = set()
                for version in value.split("\t"):
                    if version in game_versions:
                        versions.add(game_versions[version])
                mod_info[tid]["mod_game_versions"] |= versions
                continue
            if identifier == "modLanguage":
                # 如果没有值，默认是 other
                mod_info[tid]["mod_language"] = value or "other"
                continue
            if identifier == "modSafeRm":
                label = mod_safe_rm.get(value)
                if label is None:
                    logger.warning(f"帖子 {tid} modSafeRm 值 {value!r} 不在选项表中，跳过该字段")
                    continue
                mod_info[tid]["mod_safe_remove"] = label == "是"
                continue
            if identifier == "modPublishSite":
                mod_info[tid]["mod_publish_urls"].append(value)
                continue
            if identifier == "modUpdateDate":
                try:
                    mod_info[tid]["mod_update_date"] = date_string_to_timestamp(
                        value.replace("/", "-").replace(".", "-"))
                except ValueError:
                    logger.warning(f"帖子 {tid} 中包含无效的日期格式: {value}，将返回-1")
                    mod_info[tid]["mod_update_date"] = -1
                continue

        mod_info_objects = []
        for tid, info in mod_info.items():
            release = self.releases.get(tid)
            if release and 'main' in release.entries:
                main = release.entries['main']
                files = release.mod_main()
                info.update(mod_id=main.get('modId'), mod_name_cn=main['name'],
                    mod_name_en=main.get('nameEn'), mod_category=main['modType'],
                    mod_short_description=main['description'], mod_language=main['language'],
                    mod_game_versions=[VERSIONS[v] for v in main['gameVersions']],
                    mod_author_names=display_names(main['authors'], names),
                    mod_translator_names=display_names(main['translators'], names),
                    mod_safe_remove=main['safeRemoval'], mod_releases=files,
                    mod_version=files[0].mod_version if files else info.get('mod_version', ''),
                    mod_allow_direct_download=main['allowDirectDownload'])
                info.pop('mod_ai_declaration', None)
                if main['aiDeclaration']['status'] != 'undeclared':
                    info['mod_ai_declaration'] = main['aiDeclaration']
            if not info.get('mod_releases') and info.get('mod_update_date', -1) <= 0:
                info['mod_update_date'] = self.threads[tid].dateline or -1
            info.setdefault('mod_update_date', -1)
            if "mod_info_type" not in info:
                logger.warning(f"帖子 {tid} 缺少 mod_info_type，跳过该帖子")
                continue
            if "mod_id" not in info or not info["mod_id"]:
                logger.warning(f"帖子 {tid} 缺少 mod_id，跳过该帖子")
                continue
            for field in ("mod_author_names", "mod_translator_names", "mod_game_versions",
                          "mod_dependency_names", "mod_conflict_names"):
                if field in info and isinstance(info[field], set):
                    info[field] = sorted(info[field])
            mod_info_type = info["mod_info_type"]
            if mod_info_type == ModInfoType.ORIGINAL:
                mod_info_objects.append(ModInfoOriginal(**info))
            elif mod_info_type == ModInfoType.TRANSLATED:
                mod_info_objects.append(ModInfoTranslated(**info))
            elif mod_info_type == ModInfoType.REPOSTED:
                mod_info_objects.append(ModInfoReposted(**info))
            else:
                raise ValueError(f"Unknown mod info type: {mod_info_type}")

        def sort_key(mod: ModInfoTypes) -> tuple[str, int]: return (mod.mod_id, mod.thread_meta.tid)
        mod_info_objects.sort(key=sort_key)

        self.populate_download_counts([m for m in mod_info_objects if m.thread_meta.tid not in self.releases])
        return mod_info_objects

    def populate_download_counts(self, mods: list[ModInfoTypes]) -> None:
        from attachments import populate_attachment_metadata
        populate_attachment_metadata(self.session,
            ((mod.thread_meta.tid, mod.mod_releases or [], mod.mod_allow_direct_download) for mod in mods),
            'moddownload')


if __name__ == "__main__":

    # 使用上下文管理器确保 session 被正确关闭
    with get_session_sync() as session:
        dao = ModDAO(session)
        mods = dao.get_all_mods()
        for mod in mods:
            print(mod.model_dump_json())
