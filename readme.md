# Fossic API

Fossic.org 的独立 API 接口实现，因为实在改不动原来的 Discuz 大💩山了，然后也懒得学PHP。

## 系统要求
- Python 3.11+

如要使用deploy目录下的自动安装脚本，则还需要
- linux/ubuntu 系统
- systemd 支持
- apache2 作为反向代理

## 本地运行
1. 创建虚拟环境并安装依赖
```bash
python3 -m venv venv
source venv/bin/activate

pip install -r requirements.txt
```
2. 复制 `.env.sample` 为 `.env`，填写本地或只读数据库连接信息。不要覆盖已有 `.env`。
3. 如需连接服务器，先读运维仓库 `cn-hk-fossic/README.md`；只使用 SSH 别名 `cn-hk-fossic`。MySQL 无宿主机端口映射，旧的 `localhost:3306` 转发方式已不适用。不要为本地测试开放线上端口。
4. 首次启动前创建统计目录 `data/`（或 DOWNLOAD_STATS_DB_PATH 指定文件的父目录），确保服务用户可写。SQLite 是业务统计，不是可删除重建的缓存；部署权限、备份和恢复要求见 [持久下载统计](docs/download-statistics.md)。
5. 从仓库根目录启动服务
```bash
python -X utf8 -m uvicorn main:app --app-dir src --host 127.0.0.1 --port 8000
```
6. 访问 http://localhost:8000/ 检查服务状态，http://localhost:8000/docs 查看API文档

Windows UTF-8 环境与离线测试步骤、`GET /mods` 发布元数据定义见 [发布元数据与本地验证](docs/mod-releases.md)。

游戏下载字段、缓存及部署验证见 [游戏发布 API](docs/game-releases.md)。

Mod 综合推荐评分字段、所有版本下载口径及前端消费约定见 [综合推荐分](docs/mod-recommendation.md)。

Mod 总下载数、已排除下载数、分游戏版本累计量和周期存储见 [持久下载统计](docs/download-statistics.md)。本次变更仅提交代码，尚未部署；历史部署日志不代表新增 /data 挂载已上线。


Mod 生成式 AI 声明的字段、未声明规范化及公开边界见 [AI 声明协议](docs/mod-ai-declaration.md)。

## 公开列表与缓存

| GET 路由 | 返回内容 |
| --- | --- |
| `/mods`、`/games` | v1 兼容入口，每帖至多一个主项。可保留没有可用映射的旧帖；不补造版本、文件或直链。 |
| `/v2/mods`、`/v2/games` | 每个公开作品一条，使用 `(tid, entryKey)` 定位。仅输出声明和有效首帖文件共同覆盖的版本；保留折叠文件。 |
| `/v2/references` | 公开 Mod 的 `modId` 补全候选数组，含公开 Modding，保留大小写和跨帖重复 ID。 |

两代 Mod 列表均支持 `include_modding=true`，默认仅正式索引。`/meta/*` 与 Mod 列表同轮发布。字段定义见 `/docs`，跨端合成样例见 [HTTP 契约](tests/fixtures/http-v2/README.md)。[实时评分](docs/mod-rating.md)独立查库，不使用列表快照。

`SnapshotCache` 按 `MOD_CACHE_TIME`（默认 300 秒）串行刷新。每类只读取一份论坛资料，在同一 SQLite 事务中完成一次账本观测、对账、两代响应预编码（Mod 同时生成引用候选），提交后整组替换。列表请求直接返回预编码 JSON。某类查询、编码或提交失败时保留该类全部旧结果和时间戳；另一类可正常更新。撤下、改名和访客权限变化在对应类别下次成功刷新后生效。转区可短暂同时出现在两个列表，下一轮按当前分类收敛；统计必须按[账本交接流程](docs/download-statistics.md#与论坛-107-交接)移交。

### `GET /status`

顶层 `status` 表示服务在线。`cache.refresh_interval_seconds` 为刷新周期；`cache.mods`（含 Modding）和 `cache.games` 分别报告：

- `count` 为 v1 行数；`thread_count` 为两代可见 tid 的并集大小；`entry_count` 为 v2 作品数；`v1_only_count` 为仅 v1 可见的帖数。
- `isolated_count` 为含异常隔离的去重帖数，好项可能仍然可见；不等同于被 ACL 过滤的帖数。
- `last_updated`、`last_updated_iso` 为上次成功刷新时间（Unix 秒、UTC ISO，未初始化为 -1、null）。未初始化或超过两个刷新周期记为 `expired`，任一类别过期则 `cache.status` 也为 `expired`。

### 论坛只读权限与切写

按当前 `tid + sortid + fid` 匹配分类资料，Mod 限分类 1/2/3、版块 46/60/78/71，游戏限分类 9、版块 39。检查访客组 7、祖先版块、帖子与实际首帖状态、字段绑定、保护和有效期。任何非空 `releaseData` 均阻止旧字段回退，包括非法 JSON、空数组及未知版本。切写后设置 `RELEASE_DATA_ONLY=true`，不读取旧映射、直链授权及 42/45 选项值。附件授权与作品支持范围分别判断，下载时由论坛再次核验。

- 只读账号需能读取 `pre_forum_thread`、`pre_forum_typeoptionvar`、`pre_forum_typeoption`、`pre_forum_typevar`、`pre_forum_forum`、`pre_forum_forumfield`、`pre_common_usergroup`、`pre_common_usergroup_field` 和 `pre_forum_modrating_summary` 所用字段。
- 首帖按 `posttableid` 读取 `pre_forum_post` 或实际分表；附件读取 `pre_forum_attachment` 和实际 `pre_forum_attachment_0` 至 `_9` 分表。主表与明细须匹配 tid 和首帖 pid。
- 对 `pre_common_member` **只直接授予 `SELECT (uid, username, status)`**，不建视图、不授整表权限。每轮分批解析署名，只有 `status=0` 且昵称非空可用。无需论坛写权限、评分明细或私有成员资料。

本地回归：`python -X utf8 -m pytest -q`。安装 Node.js 后同时执行旧索引的 `every(isMod)` 校验。

安全加固改动、兼容边界与本地验证见 [2026-10-21 安全修复（待审核，未部署）](docs/security-2026-10-21.md)。

Mod 首次正式收录时间 `mod_indexed_at` 的语义、历史 NULL 基线和兼容回退见 [首次收录时间](docs/mod-index-time.md)。

Mod 列表 `mod_rating: {score, count}`、独立实时评分接口及 Mod/游戏旧元数据删除说明见 [评分协议](docs/mod-rating.md)。列表评分随现有快照刷新，不具备独立评分接口的实时权限语义。
