# Mod 作品推荐分

`SnapshotCache` 在含 Modding 的同轮全量刷新中使用统一 `now`，按 `(tid, entry_key)` 独立计算。游戏不参与。`/mods` 的 `mod_recommendation_score` 取主项分值，即使兼容视图的 `mod_download_count` 含有附属项贡献，也不把该帖总量代入主项公式。

```text
age = max(0, now - update_at)
score = log10(1 + T_entry) + 5 * max(0, 1 - age / 1296000)^2
```

`T_entry` 是[作品账本](download-statistics.md)的全版本累计，包括已冻结的本项贡献。未知更新时间不加新鲜度；未来时间最多加 5 分，7.5 天加 1.25 分，15 天起为 0。分数有限、非负，不提前舍入。评分、浏览、当前版本可见文件数和[原创主项置顶](mod-index-time.md)都不进入公式。

## 日期规则

- 新作品默认使用本项最新有效附件的上传 Unix 秒。迁移的 `updateDate` 是原 `modUpdateDate` 基线，日期按 UTC+8 零点解释。v1 无映射帖优先旧日期，缺失时用发帖时间。
- `release_entry_updates` 以类别、tid、作品键保存首轮观测时间和自动日期。后续只有本项首次观测之后上传的新包才能推进自动日期。补录旧包、删除文件、改名、重排、其他项更新、UID 昵称与备注、依赖和冲突、直链及跟随设置均不重置日期。`updateMode=manual` 以本项显式 `updateDate` 为准，恢复自动后读取自动时间。
- `entry_stats` 内部快照的 `update_at`、`indexed_at`、`recommendation_score` 分别表示更新时间、首次正式收录及推荐分。客户端不应从当前可见附件重复计算。计算时间复用 `/status` 的 `cache.mods.last_updated`，默认每 300 秒刷新。编码、评分或对账失败时事务回滚，保留旧快照。
