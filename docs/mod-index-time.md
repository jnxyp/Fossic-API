# Mod 首次正式收录

每次 Mod 全量刷新在同一 SQLite 事务内维护 `mod_index_state`、`mod_index_times(tid,indexed_at)` 和 `mod_entry_index_times(tid,entry_key,indexed_at)`。单位为 UTC Unix 秒。首次成功的全量刷新建立一次性基线，即使正式列表为空也生效。建表、失败的刷新或仅游戏刷新不建立基线。

- 首轮已经正式收录的帖子写入 `NULL`，表示历史时间未知。v1 库升级和旧写入器回退后再打开时，全量补齐缺少的 `(tid,'main',indexed_at)`，原样保留 NULL，不用启动时间填充。
- 之后首次正式进入索引的帖子取该轮成功刷新的统一 `now`。附属项继承主项时间，包括 NULL。仅在 Modding 出现不写正式时间；正式帖转回 Modding 时保留已有记录。
- 记录只插入一次。重排、换名、改署名或引用、上下架、重新入榜、重启及附件更换均不重置。未正式收录时仍可计下载；自动更新日期和首次收录独立。

`/mods` 的 `mod_indexed_at` 沿用主项时间。内部作品快照给出 `source`、`is_primary` 和 `indexed_at`。仅 `source == 'original'`、`is_primary == true` 且时间已知、年龄在 `[0, 15 × 86400)` 秒内的主项满足前端置顶条件；恰好 15 天到期。置顶不计入[推荐分](mod-recommendation.md)，游戏不参与。备份与恢复见[下载账本](download-statistics.md)。
