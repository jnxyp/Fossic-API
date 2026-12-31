# 游戏发布与作品下载

`GET /v2/games` 按 `(tid, entryKey)` 展开。`name` 必填；`authors` 可省略或为空数组，每项为 `uid` 或 `text`，可带 `note`。UID 按轮批量查询 `pre_common_member.uid, username, status`，不可用账号显示占位昵称。`followMainDirectDownload` 只在写入时生效，读取时以本项 `allowDirectDownload` 为准。`updateDate` 选填，留空按[附件或发帖时间](mod-recommendation.md#日期规则)计算。跨端样例见 [HTTP 契约](../tests/fixtures/http-v2/README.md)。

- 每个 `aid` 在 `files` 中只出现一次。`purpose` 为 `full`（完整包）或 `patch`（独立补丁），`language` 为 `zh-Hans / zh-Hant / en / other`，`format` 为 `zip / self_extracting / other`。版本与平台须匹配同一条 `compatibilities`，每对 `{gameVersion, platform}` 唯一。平台为 `windows / macos / linux / universal`，迁移读取时将 `android / other / unknown` 归入 `universal` 并合并重合项。
- 所有有效文件（含折叠包）每轮只入账一次。主表、分表与实际首帖必须一致，未知计数为 null，真实零为 0。仅本项授权且附件有效时提供 `forum.php?mod=misc&action=gamedownload&aid=<ID>`，实际权限由论坛入口实时核验。

`GET /games` 按 tid 倒序返回分类 9、版块 39 的兼容帖子，每帖最多一个主项。`thread_meta` 与 Mod 共用。`game_release_version` 表示资源自身版本。兼容模式仅在没有新数据时读取原映射，切写设置见[下载账本](download-statistics.md)。

- `game_releases` 仅投影主项单版本、单平台的可见文件，保留 `attachment_id`、`is_full_game`、`game_version`、`platform`、`language`、`package_type`、`release_version`、`display_name` 及附件元数据。`is_full_game` 仅在 `purpose=full` 时为真。
- `game_download_count` 为帖子累计，`game_excluded_download_count` 为该累计减去兼容列表可见有效附件去重后的计数和。内部 `entry_stats` 对每项、每帖和未分配余额输出 `current_count / excluded_count / total_count`。游戏不计算 Mod 推荐分。

## 存储、转区和缓存

`game_download_totals`、`game_download_attachments`、`game_download_attachment_stats`、`game_download_owners` 与 Mod 账本使用同一高水位、冻结、整包重分类和周期规则。切换论坛分类前先冻结，论坛确认切换后才接管，详见[本地交接命令](download-statistics.md#与论坛-107-交接)。禁止由新分类自行把原包当作首次下载重新计入。

游戏和 Mod 各有独立事务和快照，默认每 300 秒刷新。编码成功且账本提交后发布，失败保留该类旧快照；请求只读取预编码结果。刷新时间和状态见 `/status.cache.games` 与 `/status.cache.mods`。转区可能短暂共存一个刷新周期，下一轮按当前分类收敛。离线测试覆盖多环境、跨类交接、旧刷新晚到与隔离恢复，不表示已经部署。
