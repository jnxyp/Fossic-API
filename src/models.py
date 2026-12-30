from enum import Enum
from typing import List, Literal, Self
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlmodel import SQLModel


class ModInfoType(str, Enum):
    ORIGINAL = 'original'
    TRANSLATED = 'translated'
    REPOSTED = 'reposted'
    
    @classmethod
    def from_sortid(cls, sortid: int) -> 'ModInfoType':
        if sortid == 1:
            return cls.ORIGINAL
        elif sortid == 3:
            return cls.TRANSLATED
        elif sortid == 2:
            return cls.REPOSTED
        else:
            raise ValueError(f"Invalid sortid: {sortid}")

class ThreadFeaturedLevel(Enum):
    NOT_FEATURED = 0
    FEATURED_1 = 1
    FEATURED_2 = 2
    FEATURED_3 = 3

    @classmethod
    def from_digest(cls, digest: int) -> 'ThreadFeaturedLevel':
        if digest == 0:
            return cls.NOT_FEATURED
        elif digest in (1, 2, 3):
            return cls(digest)
        else:
            raise ValueError(f"Invalid digest value: {digest}")

class ThreadMeta(SQLModel):
    title: str
    tid: int = Field(gt=0, le=4294967295, strict=True)
    uid: int
    fid: int # 版块ID
    featured_level: ThreadFeaturedLevel
    views: int  # 论坛已落库的累计浏览量


class AdminNotes(SQLModel):
    mod_index_comment: str | None = None
    thread_comment: str | None = None  # db field name: adminThreadComment

class ModRelease(SQLModel):
    attachment_id: int = Field(gt=0, le=4294967295, strict=True)
    game_version_id: str
    game_version: str
    mod_version: str
    display_name: str | None = None
    download_count: int | None = None  # 无有效的本帖附件记录时为 null
    file_name: str | None = None
    file_size: int | None = None
    uploaded_at: int | None = None  # 附件 dateline，Unix 秒；未知为 null
    download_url: str | None = None  # 稳定论坛入口，不含签名或存储地址


class ModAiDeclaration(BaseModel):
    """Normalized publisher declaration, not an automated assessment."""
    model_config = ConfigDict(extra='forbid')

    status: Literal['undeclared', 'yes', 'no']
    code: Literal['undeclared', 'none', 'assisted', 'full']
    art: Literal['undeclared', 'none', 'assisted', 'full']
    audio: Literal['undeclared', 'none', 'assisted', 'full']
    text: Literal['undeclared', 'none', 'assisted', 'full']

    @model_validator(mode='after')
    def validate_dimensions(self) -> Self:
        dimensions = (self.code, self.art, self.audio, self.text)
        if self.status == 'undeclared':
            valid = all(value == 'undeclared' for value in dimensions)
        elif self.status == 'no':
            valid = all(value == 'none' for value in dimensions)
        else:
            valid = ('undeclared' not in dimensions
                     and any(value != 'none' for value in dimensions))
        if not valid:
            raise ValueError('AI declaration status and dimensions are inconsistent')
        return self

    @classmethod
    def undeclared(cls) -> Self:
        return cls(status='undeclared', code='undeclared', art='undeclared',
                   audio='undeclared', text='undeclared')


class ModRating(BaseModel):
    """Forum-computed public stars, distinct from the download recommendation score."""
    model_config = ConfigDict(extra='forbid')

    score: float | None = Field(ge=0, le=5, allow_inf_nan=False, strict=True,
        description='PHP持久化的0–5最终展示分数；不足10个有效评分时为null，非前端/API重算')
    count: int = Field(ge=0, strict=True,
        description='压缩后的历史有效票数加新评分人数，不是原始历史投票人数')

    @model_validator(mode='after')
    def validate_threshold(self) -> Self:
        if (self.count < 10) != (self.score is None):
            raise ValueError('Rating score must match the ten-rating display threshold')
        return self


class ModInfo(SQLModel):
    mod_info_type: ModInfoType
    mod_rating: ModRating | None = Field(default=None,
        description='随Mod快照刷新的匿名评分摘要；不公开的帖子不进入列表。'
                    '未评分且可公开读取时为{score:null,count:0}；不含评分身份或权重')
    mod_id: str
    mod_name_cn: str
    mod_author_names: List[str] = []
    mod_category: str
    mod_game_versions: List[str] = []
    mod_version: str  # db field name: modReleaseVersion
    mod_releases: list[ModRelease] | None = None
    mod_allow_direct_download: bool = False
    mod_safe_remove: bool
    mod_dependency_names: List[str] = []
    mod_conflict_names: List[str] = []
    mod_short_description: str
    mod_language: str
    mod_update_date: int
    mod_indexed_at: int | None = Field(default=None, gt=0, strict=True,
        description='API首次成功观测到本帖进入正式Mod索引的UTC Unix秒；'
                    '首次启用时的历史基线或尚未正式收录为null，不因编辑、重启或重新进入索引而重置')
    mod_ai_declaration: ModAiDeclaration = Field(
        default_factory=ModAiDeclaration.undeclared,
        description='发布者自愿填写的生成式AI声明，不代表质量评价或平台检测；'
                    '未声明时status及四个维度均为undeclared',
    )
    mod_download_count: int = Field(default=0, ge=0, strict=True,
        description='本发布帖跨版本、按附件去重的持久累计下载量，含已删除或排除附件的冻结贡献')
    mod_excluded_download_count: int = Field(default=0, ge=0, strict=True,
        description='未被当前 releases 有效计数覆盖的历史下载贡献，含已删除/排除附件及源计数回退差额；'
                    '与当前附件有效计数去重之和相加等于 mod_download_count')
    mod_recommendation_score: float = Field(
        default=0.0, ge=0, allow_inf_nan=False,
        description='持久累计下载总量的综合推荐分；新鲜度初始5分、15天平方衰减，随Mod快照刷新',
    )
    mod_publish_urls: List[str]

    admin_notes: AdminNotes
    thread_meta: ThreadMeta

class ModInfoOriginal(ModInfo):
    mod_info_type: Literal[ModInfoType.ORIGINAL] = ModInfoType.ORIGINAL
    mod_name_en: str = ''


class ModInfoTranslated(ModInfo):
    mod_info_type: Literal[ModInfoType.TRANSLATED] = ModInfoType.TRANSLATED
    mod_name_en: str
    mod_translator_names: List[str] = []


class ModInfoReposted(ModInfo):
    mod_info_type: Literal[ModInfoType.REPOSTED] = ModInfoType.REPOSTED
    mod_name_en: str

ModInfoTypes = ModInfoOriginal | ModInfoTranslated | ModInfoReposted



class GameRelease(SQLModel):
    attachment_id: int
    is_full_game: bool
    game_version: str
    platform: Literal['windows', 'macos', 'linux', 'universal']
    language: Literal['zh-Hans', 'zh-Hant', 'en', 'other']
    package_type: Literal['zip', 'self_extracting', 'other']
    release_version: str
    display_name: str | None = None
    download_count: int | None = None
    file_name: str | None = None
    file_size: int | None = None
    uploaded_at: int | None = None
    download_url: str | None = None


class GameInfo(SQLModel):
    game_download_count: int = Field(default=0, ge=0, strict=True)
    game_excluded_download_count: int = Field(default=0, ge=0, strict=True)
    game_release_name: str | None = None
    game_release_version: str | None = None
    game_author_names: list[str] = []
    game_allow_direct_download: bool = False
    game_publish_urls: list[str]
    game_releases: list[GameRelease] | None = None
    thread_meta: ThreadMeta


class PublicDTO(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, allow_inf_nan=False)


class TextCredit(PublicDTO):
    text: str = Field(min_length=1)
    note: str | None = None


class MemberCredit(PublicDTO):
    uid: int = Field(gt=0, le=4294967295)
    username: str
    available: bool
    note: str | None = None


class WorkReference(PublicDTO):
    refId: str = Field(min_length=1)
    note: str | None = None


class Compatibility(PublicDTO):
    gameVersion: str
    build: str
    platform: Literal['windows', 'linux', 'macos', 'android', 'other', 'unknown']
    platformNote: str | None = None
    arch: str
    jdk: str
    bundledRuntime: Literal['yes', 'no', 'unknown']
    translationLimit: str


class Installation(PublicDTO):
    method: Literal['standalone', 'directory', 'overwrite', 'installer']
    launch: str
    scope: str
    restore: str
    network: str
    outsideWrites: str


class LocalPackage(PublicDTO):
    aid: int = Field(gt=0)


class ExternalPackage(PublicDTO):
    name: str
    version: str


class PublicFile(PublicDTO):
    aid: int = Field(gt=0, le=4294967295)
    hidden: bool = Field(description='仅默认折叠，仍参与统计和授权')
    fileVersion: str
    displayName: str | None
    notes: str | None
    gameVersions: list[str] = Field(min_length=1)
    fileName: str
    fileSize: int = Field(ge=0)
    uploadedAt: int | None
    downloadCount: int | None = Field(ge=0, description='未知为 null；0 是有效计数')
    downloadUrl: str | None = Field(description='仅本作品授权时提供稳定论坛入口，否则为 null')


class GameFile(PublicFile):
    language: str
    format: str
    purpose: Literal['full', 'tool', 'patch', 'addon']
    requiresPackage: LocalPackage | ExternalPackage | None
    compatibilities: list[Compatibility] = Field(min_length=1)


class VersionPartition(PublicDTO):
    gameVersion: str
    label: str
    aids: list[int] = Field(min_length=1)
    fileVersion: str = Field(description='同区文件自身版本不一致时为「多版本」')


class WorkIdentity(PublicDTO):
    tid: int = Field(gt=0, le=4294967295)
    entryKey: str = Field(pattern=r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')
    name: str = Field(min_length=1)
    nameEn: str | None
    source: Literal['original', 'repost', 'translation']
    language: str
    gameVersions: list[str] = Field(min_length=1, description='声明与有效文件交集，使用规范版本键')


class ReferenceCandidate(WorkIdentity):
    kind: Literal['mod', 'game']
    id: str = Field(description='区分大小写，跨帖可重复')


class PublicWork(WorkIdentity):
    isPrimary: bool
    fid: int
    title: str
    threadUrl: str
    entryUrl: str
    description: str | None
    notes: str | None
    sourceUrl: str | None
    authorization: str | None
    authors: list[MemberCredit | TextCredit]
    translators: list[MemberCredit | TextCredit]
    dependencies: list[WorkReference | TextCredit] | None = Field(description='null 为历史待补，[] 为确认无依赖')
    conflicts: list[WorkReference | TextCredit] | None
    aiDeclaration: ModAiDeclaration
    allowDirectDownload: bool
    updateDate: int | None = Field(description='作品更新时间，Unix 秒')
    indexedAt: int | None = Field(description='正式收录 Unix 秒；历史基线、未收录或不适用为 null')
    partitions: list[VersionPartition] = Field(min_length=1)
    current_count: int = Field(ge=0, description='本作品当前有效 aid 去重计数，含折叠项')
    excluded_count: int = Field(ge=0, description='本作品未被当前文件覆盖的历史贡献')
    total_count: int = Field(ge=0, description='本作品累计下载，等于 current_count + excluded_count')
    views: int = Field(ge=0, description='整帖浏览量')
    replies: int = Field(ge=0, description='整帖回复量')
    rating: ModRating | None = Field(description='整帖评分，游戏不适用')


class ModV2(PublicWork):
    modId: str = Field(pattern=r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')
    modType: Literal['library', 'content', 'utility', 'feature_overhauls', 'ui', 'campaign',
                     'megamod', 'faction', 'misc', 'mod_extension']
    language: Literal['chinese', 'english', 'other', 'no_text']
    safeRemoval: bool
    recommendationScore: float = Field(ge=0)
    mod_rating: ModRating | None = Field(description='与 rating 相同，供 Mod 索引复用')
    files: list[PublicFile] = Field(min_length=1)


class GameV2(PublicWork):
    resourceId: str = Field(pattern=r'^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$')
    resourceType: Literal['base', 'translation', 'port', 'launcher', 'optimization', 'patch', 'other']
    stability: Literal['stable', 'testing', 'experimental']
    installation: Installation
    files: list[GameFile] = Field(min_length=1)
