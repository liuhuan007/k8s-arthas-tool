# docs/archive 归档说明

`docs/archive/` 保存已从 active 文档入口移出的历史设计、评审记录、旧计划、compose 草案和 demo。

归档不是删除：内容仍在仓库中，便于追溯和抽取细节；但归档文档不再作为当前实现依据。

## 归档分类

| 目录 | 内容 |
|------|------|
| `references/` | 早期 Phase 架构、旧系统设计、Agent SDK 调研 |
| `review/` | 历史评审、字段评审、设计灵感、评审清单 |
| `plans/` | 旧模块级实施计划，active plans 只保留总计划和专项计划 |
| `specs/` | 已被 active specs 替代的旧规格、对比方案和细节草案 |
| `compose/` | 局部 compose 草案、工具箱 UI 草案、mockup |
| `demos/` | 与当前定位不一致或已过期的 demo |
| `superpowers/` | 非 active 的 superpowers 规格草案 |

## 使用规则

1. 新实现不得直接引用 archive 文档作为权威依据。
2. 如果 archive 文档仍有价值，应抽取内容合并到 active specs / plans。
3. 确认内容已合并后，可在单独提交中物理删除对应 archive 文件。
4. 当前 active 入口见 `docs/README.md`。

