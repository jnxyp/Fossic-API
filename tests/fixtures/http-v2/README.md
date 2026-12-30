# 公开列表 HTTP 样例

以下是合成 SQLite 数据的完整响应体，供索引和编辑器离线共用。[接口测试](../../test_release_http.py) 固定刷新时间并逐份比对 TestClient 返回值。示例中的论坛链接仅用于校验格式，不要实际下载。

| GET | JSON |
| --- | --- |
| `/v2/mods` | [mods.json](mods.json) |
| `/v2/games` | [games.json](games.json) |
| `/v2/references` | [references.json](references.json) |
| `/mods` | [mods-v1.json](mods-v1.json) |
| `/games` | [games-v1.json](games-v1.json) |

- 作品键为 `(tid, entryKey)`，主项 `isPrimary=true`。`entryUrl` 指向原帖 `#entry-{entryKey}`。同帖的 AI 声明、直链授权、署名、更新、推荐和下载量均按作品读取；`rating`（Mod 另有同值 `mod_rating`）、`views`、`replies` 属于整帖。游戏没有推荐分，`rating` 与 `indexedAt` 为 null。时间为 Unix 秒，未知为 null。
- `gameVersions` 是规范版本键，`partitions` 提供显示标签、适用 aid 和文件自身版本（不一致时为「多版本」）。`files` 中每个 aid 只有一次。游戏应在同一个 `compatibilities` 元素内匹配版本、构建、平台、架构和运行时。`requiresPackage` 指本帖主包 aid 或外部名称与版本，不代表额外下载记录。
- `hidden` 表示折叠，仍参与统计。只有本项 `allowDirectDownload` 为真且 `downloadUrl` 非空时才展示对应论坛入口。`downloadCount: null` 表示未知，0 表示已知零。账本按当前有效附件去重，包含折叠文件；历史未被当前计数覆盖的部分计入 `excluded_count`。`total_count = current_count + excluded_count`，不要按分区重复累加或从可见文件重算。
- `authors` / `translators` 保序，`available=false` 时显示占位昵称。手填 `text` 和可选 `note` 均为纯文本。`aiDeclaration.status=undeclared` 表示未声明。依赖或冲突的 `[]` 表示明确为空，null 表示历史缺失。
- 仅对 `refId` 在候选数组中按原始大小写精确匹配 `id`。唯一命中时定位该作品；多命中时列出来源、语言、版本供选择；无命中仅显示 ID。勿按名称猜链接或把同 ID 多帖覆盖为单个对象。候选含公开 Modding；两代 Mod 列表需传 `include_modding=true` 才包含该版块。
