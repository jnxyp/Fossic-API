# Mod 作品推荐分

`SnapshotCache` 在含 Modding 的同轮全量刷新中使用统一 `now`，按 `(tid, entry_key)` 独立计算。游戏不参与。`/mods` 的 `mod_recommendation_score` 取主项分值，即使兼容视图的 `mod_download_count` 含有附属项贡献，也不把该帖总量代入主项公式。

```text
age = max(0, now - update_at)
score = log10(1 + T_entry) + 5 * max(0, 1 - age / 1296000)^2
```

`T_entry` 是[作品账本](download-statistics.md)的全版本累计，包括已冻结的本项贡献。未知更新时间不加新鲜度；未来时间最多加 5 分，7.5 天加 1.25 分，15 天起为 0。分数有限、非负，不提前舍入。评分、浏览、当前版本可见文件数和[原创主项置顶](mod-index-time.md)都不进入公式。

## 日期规则

- Mod 与游戏作品共用 `updateDate` 规则。非空值必须是有效的 `YYYY-MM-DD`，按 UTC+8 零点解释，优先于附件时间。省略或空串时，每轮使用本作品当前有效首帖附件（含折叠项）中最新的 `dateline`，无可用上传时间时取帖子 `dateline`。两者都缺失时返回 null。v2 输出 Unix 秒。
- 附件移除或转给其他作品会改变自动日期；改名、改署名或其他作品独立更新不影响本项。v1 的 `mod_update_date` 取主项时间；旧映射帖仍优先使用原日期，无映射且无日期时取发帖时间。
- `entry_stats` 内部快照的 `update_at`、`indexed_at`、`recommendation_score` 分别表示更新时间、首次正式收录及推荐分。客户端不应从当前可见附件重复计算。计算时间复用 `/status` 的 `cache.mods.last_updated`，默认每 300 秒刷新。编码、评分或对账失败时事务回滚，保留旧快照。
