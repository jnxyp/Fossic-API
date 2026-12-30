# 作品与帖子下载账本

Mod 和游戏共用 `DownloadStatsStore`，按 `kind` 分表，按 `(tid, entryKey)` 识别作品。没有 HTTP 统计写入口。论坛查询只读；生产切换两类写入时一并设置 `RELEASE_DATA_ONLY=true`，从查询中排除旧映射与直链开关（含 42/45）。兼容模式仅在 `releaseData` 没有记录或唯一记录为空串时读取旧映射，非空损坏或重复值不回退。

## 采集与对账

1. 按当前 `sortid`、`fid` 和版块范围读取。先对完整原始 `entries` 扫描 `conflicting_aids`，坏项也能否决共享附件，`requiresPackage` 只引用、不占有。单项损坏不移除其他作品的历史；冲突 aid 禁直链、冻结并告警。直链仅取本项持久化的 `allowDirectDownload`，隐藏、关闭直链和 v1 无法表示都不影响采集。
2. 批量核验附件主表 `aid/tid/pid/tableid`，按 `posttableid` 到真实首帖表查唯一 `first=1`、同版块可见首帖。附件分表 0 到 9 的 `aid/tid/pid` 必须一致，且为非图片、有非空文件名、非负大小和合法计数。仅合格附件下发 `download_count`；未知为 null，真实零为 0。上传时间未知不伪造日期。
3. 每类一次全量采集，Mod 包括 Modding。`apply_observations` 输入每帖作品和附件，输出当轮 `(tid, aid) → 源计数`。同包多版本、多环境只入账一次，来源矛盾时不挑一个数入账。`H' = max(H, source_count)`，周期增量为 `H' - H`。同一包转给另一作品时连同历史整体重分类。换包、取消登记或源回退冻结差额，重登只补超过高水位部分。删除作品或归属歧义才移入未分配余额。退出索引不清账。
4. `get_summaries` 返回 `threads[tid]`、`entries[tid, entry_key]`、`unallocated[tid]`。每层 `current_count` 为 R（当前唯一有效源数之和），`total_count` 为 T（累计），`excluded_count` 为 E（T − R）。逐附件核对 `Σ周期增量 = H`，逐作品和帖子核对 `R + E = T` 且 `E ≥ 0`，另核对 `Σ作品 T + 未分配 T = 帖 T`。没有传入当前观测时只对历史账，R 取 0。`SnapshotCache` 内部 `entry_stats` 保存可供投影的同轮两层对账结果。v1 仅显示可表达的主项，帖级累计不裁剪，v1 的排除量还包括其未展示的文件。

周期为北京时间 UTC+8 自然日 `[period_start,period_end)`，存 Unix 秒。首次采集全额入账；合法零增长也记录，缺测不写零，不重叠。停机增长归入恢复周期，不推断精确下载时间。版本归属沿用原桶，失效后按稳定版本键选择，内部小计不在 `/mods` 公开。

## SQLite 与发布

`src/download_stats.py` 的 `SCHEMA` 是 v1 原三表和两索引。保持 `PRAGMA user_version=1`；空库和已有 v1 库都在写锁下执行 `initialize_extensions`。未知版本、非空无版本库或损坏库拒绝启动。原表持续写入，旧写入器追加后重开补齐缺失的 `main` 归属和[首次收录时间](mod-index-time.md)，不覆盖既有归属和 NULL。

| 表 | 用途 |
| --- | --- |
| `{mod,game}_download_totals` | 每帖累计、开始和最后观测时间 |
| `{mod,game}_download_attachments` | `(tid, attachment_id)` 高水位与版本桶 |
| `{mod,game}_download_attachment_stats` | 每附件每周期增量，不存作品键 |
| `{mod,game}_download_owners` | 当前 `assigned / removed / ambiguous` 归属，按 `(tid,entry_key)` 建索引，周期按附件 JOIN 此表 |
| `mod_index_state`、`mod_index_times`、`mod_entry_index_times` | 首轮基线、帖级与作品级首次收录 |
| `release_entry_updates` | 每类每项首次观测与自动更新时间，独立于正式收录 |
| `release_download_transfers`、`release_download_transfer_items` | 转区阶段、两方向冻结清单与历史余额 |

单实例调度。读取论坛后，每类独立执行 `BEGIN IMMEDIATE`、重查转区、采集与对账、评分和响应编码、提交、原子发布。失败回滚并保留该类旧快照。WAL、外键、`synchronous=FULL`、默认锁等待 5 秒；正常刷新不创建缺失的库。计数上限为 2^63−1。

## 与论坛 #107 交接

本地 CLI 只操作已初始化的 SQLite。按帖保存 `scripts/release-transfer.php prepare` 的原始 JSON 至私有目录，以下命令从仓库根目录执行，设 `PYTHONPATH=src`，`$DB`、`$PLAN` 指向数据库和该 JSON。仅在版主确认单一 main 归属、核对分类、版本和附件后使用确认参数。禁止在移交期间运行旧写入器。

```bash
python -m download_transfer plan --db "$DB" --plan "$PLAN"
python -m download_transfer prepare --db "$DB" --plan "$PLAN" --moderator-confirmed > frozen.json
# PHP apply --ack frozen.json；如中断用 PHP resume，确认已 refreshed
python -m download_transfer commit --db "$DB" --plan "$PLAN" --moderator-confirmed > settled.json
# PHP finalize --ack settled.json
python -m download_transfer verify --db "$DB" --plan "$PLAN"
```

回执含 `transfer_id`（默认 `batch:tid`）、`tid`、`source_kind`、`target_kind`、`source_revision`、`target_revision`、`phase`、`items`。#107 的 `revision` 是目标版，源版减一。原样关联 `batch/token`，输出 `direction`、`entryKey=main`、`singleOwner`、`moderatorConfirmed`，`aids/highWater` 严格对应 PHP 首帖清单，未入账取零；`items` 还包括已删除包。不要公开回执。

`prepared` 双侧停采，旧账仍有效。`commit` 核对冻结高水位，在同一事务接管全部历史，源账归档并从有效汇总排除。晚到的 300 秒旧刷新也须过写锁。两类列表最多允许短暂共存一轮。中断用同一计划重跑或 `verify` 取回回执。仅在确认 PHP **尚未切换**时使用 `abort --moderator-confirmed` 解冻；已切换须完成正向移交。回滚使用原计划执行 `reverse --moderator-confirmed` 输出反向 frozen，交 PHP `rollback`；确认 `reverse-refreshed` 后执行 `commit --reverse --moderator-confirmed`，再交 PHP `finalize` 并 `verify --reverse`。各命令均需相同 `--db` 与 `--plan`。反向移交包括游戏侧新增贡献。

## 本地与Compose前置条件

本地默认 `DOWNLOAD_STATS_DB_PATH=data/download-stats.sqlite3`，从仓库根目录启动；先手工创建父目录，不覆盖已有数据库。Windows例如：

```powershell
# 以下路径相对于仓库根目录
New-Item -ItemType Directory -Force -Path .\data
$env:PYTHONUTF8='1'
.venv/Scripts/python.exe -X utf8 -m uvicorn main:app --app-dir src --host 127.0.0.1 --port 8000
```

Compose强制容器路径 `/data/download-stats.sqlite3`，新增 `./data:/data`；`.env.sample`的本地相对路径不会覆盖容器路径。根目录及源码仍只读，持久数据只用bind mount。部署前先核对实际镜像运行UID/GID（当前Dockerfile定义10001:10001），为专用data及backups目录赋正确属主和合理权限；不递归修改其他目录。不要直接compose up让Docker生成root属主目录后再以777兜底。

论坛只读账号须能查询实际首帖分表和附件表；对 `pre_common_member` 仅直接授予 `uid, username, status` 三列 SELECT。数据库/WAL/SHM及备份从Git和Docker构建上下文排除。

## 一致性备份及恢复

提供本地管理命令（不是HTTP接口），使用sqlite3 backup API，并对所有扩展表所在副本执行 quick_check、foreign_key_check 和两类逐附件及帖级历史守恒检查（含归档）；先写同目录临时文件、成功后原子替换旧备份。默认最长120秒，失败保留旧文件，不创建源库，禁止覆盖源库或带journal侧文件的活跃目标。备份目录需提前按服务用户准备，不允许其他进程同时写同一备份目标。

```bash
# 以下命令从仓库根目录运行；具体生产执行须先读节点README
# /data/backups 必须由服务用户可写，不在本命令自动创建
# Compose exec 默认沿用镜像非root用户
docker compose exec -T fossic-api python -m download_stats \
  --source /data/download-stats.sqlite3 \
  --backup /data/backups/download-stats.sqlite3
```

也可在配置好依赖和PYTHONPATH=src的本地虚拟环境执行同一模块。备份源使用只读连接，不调用initialize或修改计数。备份操作可与正常采集同时运行，包含尚未checkpoint的已提交WAL内容。**不要只复制正在使用的主库。**

部署时将上面的备份命令放在现有Restic采集之前，要求成功后才执行后续备份，非零退出不能静默忽略。Restic保留一致性产物，排除活跃主库及WAL/SHM以免把非一致副本当成恢复依据。实际hook/cron、排除规则和时区在SRE仓库节点专属Restic配置中维护，**本PR不修改服务器或该仓库**，未接好前不得宣称已纳入一致性备份。

恢复先停API，在隔离目录恢复备份、检查user_version/quick_check/foreign_key_check及四项总量一致性；通过后再切换为live数据库，检查UID/GID，确认不存在混用的旧WAL/SHM，再启动。不能向运行中的live路径直接覆盖。从旧备份恢复可能丢失备份后的贡献，需记录恢复点，不能声称绝不回退。代码回滚保留data和备份，旧写入器不识别转区隔离，须先完成相应回迁再回滚；再次启用新版沿账本继续。

## 验证与发布边界

离线测试使用临时文件和内存论坛库，不访问开发者或生产数据。覆盖冻结/重入、源数回退、版本迁移、周期边界/重叠、溢出、事务与快照回滚、请求无SQL、含WAL一致性备份恢复、OpenAPI及三种模型。

上线需另行授权：准备目录权限/备份→部署→核对总量四项恒等式及R+E=T→多轮刷新/重启验证→独立复算推荐分。破坏性删除/重分类只用测试数据演练，不删除生产附件。首周期大增是存量入账，不做趋势解释。
