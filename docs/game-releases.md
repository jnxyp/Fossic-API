# 游戏发布与作品下载

`GET /v2/games` 按 `(tid, entryKey)` 展开，每个文件按 `aid` 去重；本帖主包依赖只保留公开主包能覆盖的环境。署名取自对应作品，不统一追加官方作者。跨端样例见 [HTTP 契约](../tests/fixtures/http-v2/README.md)。

`GET /games` 按 tid 倒序返回当前分类 9、版块 39 的兼容帖子，每帖最多一个主项。`thread_meta` 与 Mod 共用。`game_release_version` 表示资源自身版本，不推断适用的游戏版本。有效 `releaseData` 按 `entryKey` 独立读取作者、译者、AI 声明、直链授权、文件与环境；UID 按轮批量查询，仅读 `pre_common_member.uid, username, status`，Python 过滤不可用账号。兼容模式仅在没有新数据时读取原映射，切写设置见[下载账本](download-statistics.md)。

- `game_releases` 仅投影主项可表示的可见包，保留 `attachment_id`、`is_full_game`、`game_version`、`platform`、`language`、`package_type`、`release_version`、`display_name` 及附件元数据。Android、多平台或跨版本包可省略，不能把它们从账本剔除。
- 每个文件只有一个 `aid`，其 `compatibilities[]` 可以覆盖多个构建、平台和运行环境。`requiresPackage.aid` 只表示依赖。所有有效唯一文件（含隐藏包）每轮只入账一次。主表、分表与实际首帖必须一致，未知计数为 null，真实零为 0。仅本项授权且附件有效时提供 `forum.php?mod=misc&action=gamedownload&aid=<ID>`，实际权限由论坛入口实时核验。
- `game_download_count` 为帖子累计，`game_excluded_download_count` 为该累计减去兼容列表可见有效附件去重后的计数和。内部 `entry_stats` 对每项、每帖和未分配余额输出 `current_count / excluded_count / total_count`。游戏不计算 Mod 推荐分。

## 存储、转区和缓存

`game_download_totals`、`game_download_attachments`、`game_download_attachment_stats`、`game_download_owners` 与 Mod 账本使用同一高水位、冻结、整包重分类和周期规则。切换论坛分类前先冻结，论坛确认切换后才接管，详见[本地交接命令](download-statistics.md#与论坛-107-交接)。禁止由新分类自行把原包当作首次下载重新计入。

游戏和 Mod 各有独立事务和快照，默认每 300 秒刷新。编码成功且账本提交后发布，失败保留该类旧快照；请求只读取预编码结果。刷新时间和状态见 `/status.cache.games` 与 `/status.cache.mods`。转区可能短暂共存一个刷新周期，下一轮按当前分类收敛。离线测试覆盖多环境、跨类交接、旧刷新晚到与隔离恢复，不表示已经部署。
