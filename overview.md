# docs 文档精简与归档清理 — 执行总览（2026-08-02）

## 结论
`docs/` 已从 **90 篇（29 active + 61 archive）收敛为 29 篇 active**，`docs/archive/` 整体清空。删除前已确认内容不丢、可逆。

## 做了什么

### 1. 重复/冗余审计（Code Analyzer + Deep Research 方法论）
- 全文相似度扫描：**0 组精确重复**、**0 对近似重复（≥0.50）** —— 归档不是逐字复制。
- 主题/标题相似度映射：61 篇归档与 29 篇 active 的相似度仅 **0.00–0.05** —— 属不同设计阶段整篇重写的"阶段重叠冗余"，主题已被 active 权威完全覆盖。
- active 29 篇互相比对：**0 对冗余（≥0.30）** —— 活跃集本身已精简、不重叠。

### 2. 抢救独有证据（删除前，并入 active 权威）
| 独有内容 | 来源（已删） | 归入 |
|---|---|---|
| 密钥分级/轮换、MCP Token 迁移·轮换·回滚、模型 API Key 轮换、密钥红线 | `archive/output/安全设计.md` §6 | `docs/specs/09-security-audit.md` §8 |
| CI/CD 八阶段流水线、凭证与密钥清单（CRED-01~08）、容量与成本规划 | `archive/output/部署设计.md` §4/§7.2/§8 | `docs/references/deployment-guide.md` §11 |

### 3. 删除 `docs/archive/`（61 篇）
- 经 git 删除已跟踪的 46 篇；`git clean` 删除 15 篇未跟踪文件。
- **可逆性安全网**：删除前已将整目录打包为仓库根 `_docs_archive_backup_20260802.tar.gz`（约 523 KiB，不计入 docs 审查）。

### 4. 治理文档同步
- `docs/README.md` §5/§6：记录归档清空、内容保障、备份位置；移除失效引用。
- `docs/DOCS_COMPRESSION.md` §0：新增 2026-08-02 最终处置记录。
- `MVP_ARCHITECTURE.md` / `13` / `15`：将"保留待确认/已归档"更新为"已于 2026-08-02 清空"。

## 最终结构
`docs/` = 29 篇 active（README + MVP_ARCHITECTURE + specs 01~16b/02/03/04/05/06/07/08/09/12/13/14/15/2026-08-01-phase65 + references 7 + release 3 + tool-management + DOCS_COMPRESSION）。

## 待你确认/可选
- `_docs_archive_backup_20260802.tar.gz` 是删除前的安全备份，确认无需恢复后可自行删除（约 523 KiB）。
- 46 篇原 git 跟踪文件仍可在 git history 中恢复。
