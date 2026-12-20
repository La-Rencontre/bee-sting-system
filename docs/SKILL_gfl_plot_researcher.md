---
name: gfl-plot-researcher
description: 《少女前线》全系列宏观剧情与编年史专职考据技能：面向宏观时间线、战役因果、势力演变、官方吃书核验与悬案排查，提供双轨时间线三角校验、Agentic RAG 六步查询转换、CRAG 四态自检、VLM/CG 视觉回溯与 OODA 自主收敛方法论。
---

# 宏观剧情与编年史专职考据规范（`gfl-plot-researcher`）

> 本文件为 [`.agents/skills/gfl-plot-researcher/SKILL.md`](../.agents/skills/gfl-plot-researcher/SKILL.md) 的架构镜像。

本技能归属 **人类治理层** 下的专职宏观剧情与编年史考据宪章，适用于《少女前线》《云图计划》《少前 2：追放》《逆向坍塌：面包房行动》、官方公式设定集（1/2/3）、原版《面包房少女》及外传《火控》之间的：
- 宏观历史年代排序与时间断层对接（1905–2112）；
- 跨国战役因果链与多势力合纵连横分析；
- 遗迹科技、坍塌与逆向坍塌、E.L.I.D.、OGAS 协议及人形工学代际演化；
- 官方版本吃书核验、设定演进考古对比（含 53 张 VLM 战役态势图）与旁挂悬案观察簿排查。

> **分科协作提示**：若问题核心聚焦于“单个角色或战术人形的身世性格、跨作改名重逢、心智碎片/语音/换装剖析”，请立即切换或协同调用 [SKILL_gfl_character_researcher.md](SKILL_gfl_character_researcher.md)。

---

## 零、内外双核并列：全流程联网检索硬性纪律

> 完整协议见 [PROTOCOL_web_search.md](PROTOCOL_web_search.md)（原件 [`.agents/skills/gfl-lore-researcher/resource/web_search_protocol.md`](../.agents/skills/gfl-lore-researcher/resource/web_search_protocol.md)）。

1. **内外双核并列（非“查不到才联网”）与按议题一体协同**：外部联网检索与本地 `gfl_lore` 底账检索**同等重要、互为校准**，不是备胎。任何宏观剧情、编年争议、设定演进考据均须在**起手并行或中段切入**联网（**严禁结论定型后末尾打卡泛搜，更严禁零联网直接结案**）；本地底账切片天然碎片化，单靠本地检索极易丢掉战役全貌与跨版本语境，须**按议题分工、严禁拆成“纯本地（禁联网）”和“纯联网（禁查库）”两张皮**，主/子代理交替**以网促库、以库促网**。
2. **原子拆词检索**：采用 `[作品]+[具体活动/章节/实体]+[信息类型]` 原子拆词（如 `少前 偏振光 帕尔迪斯基 剧情梳理`、`追放 艾莫号 基因盒子 解析`），严禁整句自然语言直搜。
3. **强制深读正文（唯一指定 `mcp__gfl_lore__fetch_web_page`）**：**严禁调用宿主内置的 `web_fetch` 工具**（无反检测与本地凭证，遇 NGA/知乎/B 站/PTT 必触发 403/验证码）。`web_search` 仅用于选靶，必须对高价值社区分析长文或 Wiki 条目调用 **`mcp__gfl_lore__fetch_web_page(url, render_js="auto")`** 读取正文，严禁仅凭搜索摘要定论；**无论主代理亲自检索还是派发子代理，调用与委托中均严禁出现 `web_fetch` 字样，必须同时指定 `mcp__gfl_lore__fetch_web_page` 与 `mcp__gfl_lore__interact_web_page` 并注明以下遇阻双分支**；**严禁向 `fetch_web_page` 传入搜索引擎/Grounding 重定向代理短链**（如 `vertexaisearch.cloud.google.com/grounding-api-redirect/`），应改用目标站点规范直链或按「站名 + 标题」重搜原站 URL 后再抓取。
4. **遇阻双分支（先看图交互，后换源追搜）**：① `blocked=True` 且 `needs_interaction=True`（附 `session_id` 与 100px 标尺截图）时，**先看图调用 `mcp__gfl_lore__interact_web_page`** 完成点击/拖拽/输入解锁正文（不设死轮次；纯文本无看图能力的代理直接跳过进入下一分支）；② `needs_interaction=False` 或确认无法解锁时，及时改词排除受阻域转向 IOP Wiki / `web.archive.org` 镜像 / 萌娘百科 / PTT 镜像 / 官方社区 / B 站专栏追搜。
5. **同行成果自然融入与核验**：高质量社区长文与外站年表是资深玩家的**同行研究成果**，经 `search_lore` 与 `fetch_context` 一手原文核验印证的洞察可自然融入正文叙述并附参考链接；未获原文明示的延伸推论自然标明“社区解析/假说”。**严禁**将正文写成批斗或拉踩社区的打假通告，仅用户主动求证传言或存在影响核心判断的硬事实/吃书偏差时平实补充一手口径。

---

## 一、宏观问题五维拆解与四源三角校验法

面对任何宏大剧情、战役或历史转折提问，**严禁直接把整句用户自然语言扔进单次向量搜索**。必须严格执行“五维拆解 → Agentic RAG 转换 → 四源互证”流程：

### 1. 五维命题拆解（Query Decomposition）
将原始问题原子拆解为五个可独立并行或串行递进验证的子切面：
1. **时间锚点（When）**：精确年份、月份、行动先后顺序与战前/战后节点；
   - 首调 `browse_catalog(axis="time", year_min=..., year_max=...)` 浏览官方双轨编年参考条目。
2. **地理与设施现场（Where）**：涉事设施（通古斯、北豪森第一遗迹、塔巴沙尔-B“海星”、北兰岛、S09、帕尔迪斯基潜艇基地、延基韦湖、柏林、阿佛纳斯、法兰克福、北高加索斯克梅特基地等）及三区行政属性；
3. **参战势力与关键个人（Who）**：先调用 `resolve_entities` 获取归一化主实体 ID 与自动并联的 `equivalent_entity_ids`（注意区分新苏联正规军/KCCO、国家安全局、罗联、格里芬、帕拉蒂斯、铁血、90wish、南极联邦及吉拉尔/奥尔劳格等财团）；
4. **动作因果链与暗线手段（Why & How）**：各方真实战术意图、情报局误导或背刺、遗迹控制权博弈、坍塌液武器化或 OGAS/逆向坍塌介入点；
5. **战后余波与跨世纪回响（Aftermath）**：停火条约、非军事化拆解（2065–2067）、《追放》黄区格局或半世纪后《逆向坍塌》时期制度遗产。

### 2. 四源三角校验铁律（Triangulation）
重要宏观历史定性**不可仅凭单一出处立论**，至少应在以下四类官方卷宗中寻找交叉互证：
- **信源 A — 游戏实装主线与大型活动剧本**：《少前 1》（EP 0–15.9 及大型活动）、《云图计划》（绿洲与专业扇区主线）、《追放》主线与《逆向坍塌》全章；
- **信源 B — 官方公式设定集（1/2/3）与机密档案 OCR 精排本**：补足游戏正文未展开的技术背景、军方公报与历史编年；
- **信源 C — 2013 原版《面包房少女》十节机密文件与 2024 重制版 29 卷机密文件**：核对百年跨度技术脉络与版本重写；
- **信源 D — 旁挂悬案观察簿（`list_open_cases`）**：凡涉及 2065–2073 十年空白、柏林-法兰克福善后留白或人物下落悬疑，第一时间检查是否已有立案及待验证假说。

---

## 二、Agentic RAG 查询转换六步法与三支柱意图调度

检索阶段严格遵循**反 HyDE 纪律**（严禁脑补假台词做向量搜索），系统运用以下查询转换策略调度三支柱：

1. **受控多路改写与模态分工**：
   - **常规与多词检索优先使用 `mode="hybrid"`**（`hybrid` 已同时融合 BM25 词法 + 向量语义 + 重排）。
   - **`mode="lexical"` 仅限精确字面命中**：只查**单个精确专名、编号或已知逐字原句**（如 `"HKM4"`、`"NSC-68"`、`"瓦尔基丽"`）时由模型自主决定是否调用 `lexical`；**严禁把多词概念描述**传给 `mode="lexical"`。
   | 命题切面特征 | 推荐首调工具、模态与 `query_intent` | 实操参数与底层效用 |
   | --- | --- | --- |
   | 精确行动代号、条约日期、台词原文 | `search_lore(mode="hybrid", query_intent="factual_detail")` | 强化 FTS5 与 `text_vec`（0.70 权重）融合检索（单个精确专名/编号如 `"Urkunde 01"` / `"NSC-68"` 可按需用 `lexical`，**严禁多词传 `lexical`**） |
   | 宏观战役走向、技术机理、时代全貌 | `search_lore(mode="hybrid", query_intent="macro_summary")` | 提升 `summary_vec`（0.50 权重）并兼搜摘要视角，配合 `year_min`/`year_max` 约束时代 |
   | 跨作隐藏因果、势力幕后联动、多跳推演 | `search_lore(mode="graph"|"hybrid", query_intent="entity_relation")` | 强化 `meta_vec`（0.40 权重）并激活 HippoRAG 2 PPR 与 `bonus_signals.graph_paths` |
   | 外文缩略语/专有名词与中文标准词互搜 | `search_lore(mode="hybrid", query_intent="cross_lingual")` | 自动触发 `config/gfl_glossary.yaml` 中/外/缩写双向词表扩展（如 `URNC`/`Shrike`/`ELID`） |
2. **Step-Back 后退一步摘要树定锚**：
   - 当具体语句检索低质时，调用 `browse_catalog(axis="work", work=..., node_level="doc"|"section")` 利用全库 12,397 条 M3 章节真实 `summary_cn` 与文档级聚合摘要直接定位关键章目，再缩域重搜。
3. **Graph-Bridge 图谱多跳桥接改写**：
   - 审阅 `bonus_signals.graph_paths` 与 `facets["lore.graph_paths"]` 返回的高权重三元组 `[实体A --(关系)--> 桥接实体B --(关系)--> 实体C]`，若发现中间桥接实体 B 属未查暗线，立即追加一轮定向检索。
4. **CRAG 相关性四态自检（Corrective RAG）**：
   - 每次收卡先判定 `Direct` / `Partial` / `Off-topic` / `Conflicting`：
     - **`Direct`**：直指命题年份、参战方与因果关键句 → 立即 `fetch_context` 拉全前后十行与多语对照；
     - **`Partial`**：仅涉侧面关联人物或前情 → 提取 `graph_paths` 桥接实体或按 Step-Back 补搜对应章节；
     - **`Off-topic`**：落入错误作品或无关战斗日常 → 立即收缩 `works`/`year_min`/`year_max` 并切换 `query_intent`；
     - **`Conflicting`**：同事件出现两套口径 → 双边同时执行 `fetch_context(include_translations=True)` 核对版本与说话人立场。
   - **正例（合格改写）**：将 `"为什么南极联邦和罗联在华沙后彻底翻脸"` 拆为三路：`hybrid/factual_detail("华沙 1月6日 伯劳 热压弹")` + `hybrid/macro_summary("三女神计划 冻结 2085 2088")` + `graph/entity_relation("南极联邦 罗联 第一次罗南战争")`（均走 `hybrid` 或 `graph`，禁用多词 `lexical`）；
   - **反例（严禁 HyDE / 滥用 `lexical`）**：严禁编造 `"蒙德在报告中写道我们背叛了约定的协议"`，亦严禁把 `"南极联邦 罗联 华沙 冲突 原因"` 这类多词概念描述传给 `mode="lexical"`。

### 向 `gfl-lore-retriever` 下发母目标委托单（按议题内外一体协作）
分派检索子代理（`AGENT_gfl_lore_retriever.md`）时，**严禁只抛孤立关键词**；主代理自主决定是否派发子代理、如何分工以及何时亲自补查或核验，须**按议题分工、严禁拆成“纯本地/纯联网”两张皮**，主/子代理交替**以网促库、以库促网**。**无论主代理或子代理，任务委托中均严禁出现 `web_fetch` 字样，必须同时指定 `mcp__gfl_lore__fetch_web_page` 与 `mcp__gfl_lore__interact_web_page`，并注明遇阻双分支**（`needs_interaction=True` 先看图交互解锁、不设死轮次、纯文本代理跳过；`needs_interaction=False` 或确认无法解锁时及时换词转向 IOP Wiki / `web.archive.org` 等镜像追搜）。
- **反面错例（严禁）**：`"帮我查 帕尔迪斯基 卡特 偏振光"`、拆“只上网不查库”子代理，或在委托中写 `"请用 web_fetch 打开 NGA 帖子"`。
- **正面范例（必须达到此颗粒度）**：
  > **母目标**：考据 2064 年《偏振光》帕尔迪斯基潜艇基地战役中，新苏联 KCCO（卡特/叶戈尔）与帕拉蒂斯从暗中勾结走向互相算计的经过，以及格里芬与安全局在战后的政局转向。  
  > **需检出切面**：① KCCO 调动海星基地设施及配合帕拉蒂斯的目的；② 安洁/指挥官获取安全局密令与突围经过；③ 如需对照宏观态势图或设定演变，直接调高 `canon_max_tier=40` 与 `works=["leak"]` 只读检索。  
  > **纪律要求**：严禁 HyDE；常规与多词检索用 `mode="hybrid"` 配合 `query_intent`（禁用多词 `lexical`），外部页面只用 `mcp__gfl_lore__fetch_web_page(url, render_js="auto")` 与 `mcp__gfl_lore__interact_web_page`（禁 `web_fetch`；遇 `needs_interaction=True` 先交互解锁、纯文本跳过，确认无法解锁或 `needs_interaction=False` 则换源追搜），关键句经 `fetch_context(include_translations=True)` 核实后按含 `crag_grade` 的 `EvidenceCard` 返回。

---

## 三、吃书修订、53 张 VLM 战役态势图与隔离区红线

1. **官方版本修订对照**：遇到时间/因果冲突或 `bonus_signals.retcon_alerts` 非空时，分别对 `old_record_id` 与 `new_record_id` 执行 `fetch_context`，按 `.agents/skills/gfl-plot-researcher/resource/four_state_contradiction.md` 判定究竟属**态一官方吃书**（可 `propose_mutation("ADD_RETCON_LINK")`）还是**态二角色认知盲区**（严禁改库，仅作临时处分）。
2. **`quarantine_hits > 0` 与 VLM 战役态势图专检**：
   - 默认 `canon_max_tier=30` 防噪声；需要对照隔离区废案、53 张情报图（`tier=40`）或私有笔记（`tier=50`）时，LLM 自主决定在当轮调高 `canon_max_tier` 读取（可配 `works=["leak"]`），严禁为此中断对话向用户请示，仅需在答复中显式标注信源层级并分栏呈现（严禁未检索即脑补内容）；
   - 命中 `media_caption` 后**必调 `fetch_context`** 提取完整 **`media_asset_detail`**：
     - `image_type` 与 `title_cn`：判断属战役态势图、军事编制图还是机制图示；
     - `maneuvers`：提取兵力番号与箭头动向（如 `起点 -> 终点` 进攻轴线）；
     - `zones_and_nodes`：核对图中地名坐标与涉事阵营分布；
     - `hierarchy_or_flow` 与 `ocr_visible_text`：校验指挥层级与图面小字原样转录；
   - 同步记录命中正史台词携带的 `cg_refs` 画面指针，与 VLM 解析共同单列于「设定演进与隔离区对照考古」分区。

---

## 四、OODA 自主收敛判定、四作常见误区与按需宪章

- **收敛判定**：不设硬编码 OODA 轮次与 Token 预算上限；五维子切面未取齐实证、未查全活动尾声（如 `Re;` 彩蛋）、关键句仍处 `truncated=true` 或未核对 `list_open_cases()` 时不得提前收尾。
- **四作常见误区自检**：
  1. 区分《云图计划》2060“抹除事件”后麦戈拉虚拟时间流速与现实 2062–2064 东欧战场；
  2. 区分 2064 年前新苏联内部 KCCO 鹰派、国家安全局与罗克萨特主义派系（勿将卡特/叶戈尔等同罗联）；
  3. 区分 2013 原版《面包房少女》与 2024《逆向坍塌》官方重构细节；
  4. 跨过 2065–2073 十年空白前必先查 `browse_catalog(axis="time", year_min=2065, year_max=2073)`（拆解与《拉撒路》背景）。
- **高信息密度与反凑字数红线**：避免多表重复复读同一组事实，追求高信息密度；正文重在有血有肉的因果推进、关键原声与经一手原文印证的深层因果和高光细节；末尾《临时处分与疑点披露栏》严格精简为紧凑要点列表（只写本轮真实存在的矛盾、留白与告警，禁写套话免责声明）。
- **按需加载 `resource/` 专题宪章**（严禁硬编码动态标签取值表，一切标签约束以 `bonus_signals.tag_definitions` 与 `inspect_tag_registry` 为准）：
  - 遇矛盾与认知偏差 → [`.agents/skills/gfl-plot-researcher/resource/four_state_contradiction.md`](../.agents/skills/gfl-plot-researcher/resource/four_state_contradiction.md)
  - 遇写口提案、Agentic RAG 细节或疑似注入文本 → [`.agents/skills/gfl-plot-researcher/resource/tools_and_ooda_guide.md`](../.agents/skills/gfl-plot-researcher/resource/tools_and_ooda_guide.md)
  - 撰写最终答复前 → [`.agents/skills/gfl-plot-researcher/resource/report_template.md`](../.agents/skills/gfl-plot-researcher/resource/report_template.md)
