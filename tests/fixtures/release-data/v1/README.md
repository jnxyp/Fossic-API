# releaseData v1 共用测试向量

以 UTF-8 原文读取 `.json` 和 `.raw`，不要先反序列化再转存。文件名开头的数字是 `sortid`。对照 [契约](../../../../docs/release-data-schema.md) 和 [结构 Schema](../../../../docs/threadsort/release-data.v1.schema.json)；重复键、数字 token、字节预算、外部分类及跨项语义须在 JSON Schema 之外检查。仅用普通 `JSON.parse` 会丢失重复键和整数的词法形式。

| 目录或文件后缀 | strict | draft | migration |
| --- | --- | --- | --- |
| `valid/` | 通过 | 通过 | 通过 |
| `migration-or-draft/*-deleted.json`、`*-empty-section.json`、`*-missing-id.json` | 拒绝 | 通过 | 通过 |
| `migration-or-draft/*-undeclared.json`、`*-unconfirmed.json` | 拒绝 | 拒绝 | 通过 |
| `invalid/` | 拒绝 | 拒绝 | 拒绝 |

`1-main` 同时是历史主项规范化目标。UID 2 模拟正常用户，4000000000 模拟已失效用户，不能因失效改写署名。`2-hidden` 验证全隐藏；`3-mixed` 的附属项分别跟随 AI 和直链，覆盖大小写不同的 ID；`9-environments` 含同帖主包和独立分发补丁，逐项提供 `resourceId`。依赖和冲突只用 `refId` 或手填作品名称 `text`；`3-cycle`、`9-cycle` 验证同帖环，`3-duplicate-main` 验证重复引用。`1-legacy-key`、`1-legacy-id` 均应拒绝。校验失败必须保留原文；非空输入均不触发旧授权回退。

## 确定性边界生成规则

- 下载隔离：`invalid/1-shared-broken.json` 的 `addon` 名称为 `null`，主项允许直链。两项共享 101，交换顺序仍应在原始扫描中检出冲突，禁止直链和计数。仅把坏项的附件改成 123，主项在首位时 101 可用，123 不可用。
- 原始空白：三个字节 `20 0A 09`，任何模式都拒绝。非法 UTF-8 用单字节 `FF`。对象只含 `"revision":1e999` 之外，还要用 `1-main` 替换 revision 的数字 token 为 `1.0`、`1e0`、`1e999`、`0`、`-1`、`4294967296` 和字符串 `"1"`，都拒绝。
- 解析器单测：`[` 重复 N 次，接 `0` 和 N 个 `]`，N=32 通过、33 拒绝。用一维数组放 N−1 个 `0`，根也计数，N=10000 通过、10001 拒绝。这里只测解析预算，不能用数组通过发布结构校验。
- 给 `1-main.json` 末尾补 ASCII 空格至 262144 个 UTF-8 字节，通过；再补一个即拒绝。对这两份原文分别按 Discuz 顺序把 `&`、`"`、`<`、`>` 换成 `&amp;`、`&quot;`、`&lt;`、`&gt;`，读取时解一层，结果相同。禁止对已经是 JSON 的字面 `&quot;` 再解码。
- 实体长度门单测：重复 ASCII `x` 至 1572864 字节通过，再加一个拒绝。这不是合规的 JSON 样例。合法文档不可能每字节都是双引号；用 [最大表单生成器](../../../release-data-fixture.php) 的 `release_maximum(sortid)` 分别生成四个 262144 字节的真实请求，规范化、转义后均大于 1 MiB，读取应成功。无需提交大文本副本。
