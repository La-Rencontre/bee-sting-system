---
name: gfl-data-curator
description: 《少女前线》考据知识库统一数据策展与增量维护指南：协助用户将零散笔记、官方月更、多格式文档与多模态附件标准化入库、修改、软/硬删或恢复，严格执行只读预检（preview_ingest_mutation）、动态/静态权限分层、多模态文本检索提醒及艾莫号图书馆人工审阅流。
---

# 《少女前线》知识库数据策展规范（`gfl-data-curator`）

本文件为 [`.agents/skills/gfl-data-curator/SKILL.md`](../.agents/skills/gfl-data-curator/SKILL.md) 的架构镜像，配合 [AGENTS.md](../AGENTS.md)、只读检索引擎 `gfl_engine`、隔离写口 `propose_mutation` 及离线治理工具 `gfl-admin` / `run_incremental_update.py` 运行。

---

## 一、目标空间分流与双档位校验规则

在协助用户执行任何入库、修改或删除前，先判定目标空间（`target_store`）：

| 维度 | 动态空间（默认 `private_notes` / 自定义空间） | 静态主库（`official_canon`） |
| :--- | :--- | :--- |
| **适用内容** | 个人考据笔记、实体综述、剧情假说、临时整理资料、非官方摘录 | 官方月更活动、词典补全、正史勘误、经核实的官档修正 |
| **开放权限** | 完整 CRUD（增 / 改 / 软删 / 硬删 / 恢复 / 挂附件） | 向用户开放完整 CRUD，但须走严格校验与人工二次批准 |
| **校验档位** | `flexible`（宽松模式） | `strict`（严格模式，强制启用） |
| **缺省与可选字段** | `work` 缺省 `"cross_work"`；`doc_type` 支持 `research_note` / `entity_profile` / `theory`；`story_year_min` / `story_year_max` **允许留空（`None`）**；`section_title_cn` 缺省继承 `title_cn`；`canon_tier` 缺省 `50`；推荐填写 `related_entities` | `doc_id`、`work`、`doc_type`（官档枚举）、`title_cn`、`section_title_cn`、`canon_tier`（`10–30`）必填 |
| **备份策略** | **每次写前自动滚动备份**（`backups/dynamic/<space_id>/`，保留 20 份），并支持 `export-readable` 导出纯 Markdown | 统一分发卡带，默认不做全量拷贝（仅显式 `--backup-static` 时备份） |

---

## 二、标准执行流（强制“先预检、后提单、再离线执行”）

1. **格式归一化**：由 LLM 负责将用户的零散文本、对话摘录、Markdown 笔记或截图信息整理为合法的 `IngestMutation` payload，不要求用户手写 Schema。
2. **只读预检（必经步骤）**：调用 `preview_ingest_mutation(op_type, target_store, payload)`。该工具**不写 `staging.db`**，用于返回字段校验结果、目标 `doc_id` 冲突状态、影响行数与 `warnings`（含 `searchable_text_missing`、`official_canon_high_risk`）。
3. **向用户确认**：
   - 若为动态空间且预检无阻断错误：简明展示目标 `doc_id`、标题、单元数、附件数与所有告警，经用户确认后调用 `propose_mutation`。
   - 若为 `official_canon`：**必须**完整展示 `official_impact_summary` 与 `official_canon_high_risk` 警示，取得用户明确授权后方可调用 `propose_mutation`，并告知用户需在离线控制台带 `--allow-official-canon` 批准生效。
4. **提交隔离提案**：调用 `propose_mutation(op_type, target_store, payload, rationale, idempotency_key)` 写入 `staging.db`。支持以下 5 类文档原语：
   - `UPSERT_DOCUMENT`：新增或整体覆盖写入文档。
   - `PATCH_DOCUMENT`：局部修订已有文档的元数据、正文单元或标签。
   - `DELETE_DOCUMENT`：删除文档（默认 `delete_mode="soft"`）。
   - `RESTORE_DOCUMENT`：将软删文档恢复为 `active` 并重新投影建索引。
   - `ATTACH_MEDIA`：向已有文档追加多模态附件。
5. **离线审批与生效**：提示用户在本地终端通过 `gfl-admin` 审批（`admin_cli.py`），或通过 `scripts/etl/run_incremental_update.py` 批量导入。在线 LLM 严禁尝试直接读写 `cartridges/` 或 `data/ledger.db`。

---

## 三、多模态数据（图片等附件）强制 SOP

当前向量底座（`Qwen/Qwen3-Embedding-4B`）与关键词索引（SQLite FTS5）**仅对文本有效**。附件原件会按 SHA-256 存入卡带的 `media/` 目录并登记至 `media_assets`，检索引擎在 `fetch_context` 返回体的 `media_refs` 中回传路径，供原生多模态模型直接看图；但**纯图片无法被检索召回**。

处理含图数据时必须按以下分支执行：

1. **明确告知用户检索限制**：说明原图会保留并可由多模态模型读取，但检索阶段必须依赖文本投影（`caption_cn` / `ocr_text` / 正文单元）才能被召回。
2. **当前 LLM 具备视觉能力**：主动读取用户提供的图片，提取「核心实体 + 画面可见文字 OCR + 简洁考据说明」，交用户确认后填入 `attachments[].caption_cn` 与 `attachments[].ocr_text`（并同步补充到正文或 `related_entities`）。
3. **当前 LLM 为纯文本模型**：引导用户口述或粘贴简短文字说明与关键实体名，写入 `caption_cn` 后再挂载 `source_path`。
4. **用户坚持仅存裸图**：允许按 `attachments: [{source_path: "..."}]` 入库，但必须将预检返回的 `searchable_text_missing` 告警原样提示用户，告知其后续仅能按 `doc_id` / `asset_id` 定点读取。

---

## 四、修改、删除与吃书处置红线

1. **改前必查原文**：执行 `PATCH_DOCUMENT` 或 `DELETE_DOCUMENT` 前，须先用 `browse_catalog` 或 `fetch_context` 核实目标 `doc_id`、当前状态与原文切片边界；**严禁持久化引用 `chunk_id`**。
2. **区分“官方吃书”与“录入错误”**：
   - 剧情前后版本设定冲突（官方吃书）：**严禁直接删除旧正史文本**，应优先提交 `ADD_RETCON_LINK` 保留双版本对照。
   - 错别字、断行错乱、重复录入或过期私人草稿：使用 `PATCH_DOCUMENT` 或 `DELETE_DOCUMENT`。
3. **默认软删，硬删须显式确认**：
   - `DELETE_DOCUMENT` 默认 `delete_mode="soft"`：立即从 FTS5 与 LanceDB 活跃索引中剔除（保证检索零泄露），同时在 `ledger.db` 保留原件，可随时通过 `RESTORE_DOCUMENT` 无损恢复。
   - 仅当用户明确要求彻底擦除时才设置 `delete_mode="hard"`，且须在预检提示不可恢复。
4. **标签遵循 OOP 运行时反射**：若需附带 `tag_assertions`，先调用 `inspect_tag_registry` 核对合法 `tag_name` 与取值范围，严禁硬编码或捏造系统保留标签（`sys.*`）。

---

## 五、本地批量投递与艾莫号差量审阅模板

### 1. 本地目录投递（`data/inbox/`）最小 Markdown 模板

动态考据文档无需填写 `story_year_min` / `story_year_max`；正文按 `## ` 自动拆节，相对路径图片语法自动挂载为附件：

```markdown
---
doc_id: note_m4a1_ogas_links
title_cn: M4A1 与 OGAS 协议关联考据
doc_type: entity_profile
work: cross_work
related_entities:
  - M4A1
  - 丹德莱
---

## 核心线索整理
正文考据内容写在这里。

![海星基地节点示意图](assets/starfish_diagram.png)
```

离线批量导入与可读导出命令：

```powershell
# 预览与导入动态空间（加 --auto-sidecar 自动启停本地 RTX 5070 向量边车）
uv run python scripts/etl/run_incremental_update.py inbox --path data/inbox --space private_notes --dry-run
uv run python scripts/etl/run_incremental_update.py inbox --path data/inbox --space private_notes --auto-sidecar

# 将动态空间一键导出为纯 Markdown + 媒体目录便于备份阅读
uv run python scripts/etl/run_incremental_update.py export-readable --space private_notes --out backups/readable_notes
```

### 2. 艾莫号图书馆（ElmoLibrary）严格差量审阅流

上游快照**严禁直写 `official_canon`**，必须走只读差量审计 + 人工逐条批单：

```powershell
uv run python scripts/etl/run_incremental_update.py elmo-diff --snapshot <snapshot_dir> --ledger cartridges/official_canon/ledger.db --staging data/staging.db --report data/intermediate/elmo_review_report.md
```

- 审阅 `elmo_review_report.md` 中的 `NEW` / `MODIFIED` / `REMOVED` 与异常拦截项（`empty_content`、`suspected_truncation`、`speaker_structure_lost`）。
- 被拦截提案带 `requires_manual_override: true`，须人工确认无误后在 `gfl-admin` 显式加 `--force-override --allow-official-canon` 方可放行。
- 上游消失文档生成 `ELMO_REVIEW_UPSTREAM_REMOVED`，批准仅代表“已知悉”，**绝不自动删除主库文档**；确需下线时另行提交 `DELETE_DOCUMENT`。
