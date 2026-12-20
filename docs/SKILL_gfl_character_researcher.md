---
name: gfl-character-researcher
description: 《少女前线》全系列人物与人设专职考据技能：面向跨作身份谱系五阶段重建、26组自动等价展开、Agentic RAG 查询转换与 CRAG 自检、碎片化文本权重纪律、角色认知状态三层剥离、多语原文核查与自维护沉淀。
---

# 人物与人设档案专职考据规范（`gfl-character-researcher`）

> 本文件为 [`.agents/skills/gfl-character-researcher/SKILL.md`](../.agents/skills/gfl-character-researcher/SKILL.md) 的架构镜像。

本技能归属 **人类治理层** 下的专职人物档案与人设考据宪章，适用于《少女前线》《云图计划》《少前 2：追放》《逆向坍塌：面包房行动》及设定集中：
- 角色跨作代号更名、素体流转与等价身份谱系对齐；
- 性格底色、创伤弧光、心智演化与战斗/处世风格剖析；
- 角色档案、MOD3 回忆、尘烟记录、好感/誓约语音与换装故事的权重裁决；
- 记忆清洗/心理伪装等“不可靠叙事者”认知偏差剥离与多语原文微调比对。

> **分科协作提示**：若问题重在“宏大历史年表、跨国战役经过、政体条约与势力整体胜负走向”，请立即切换或协同调用 [SKILL_gfl_plot_researcher.md](SKILL_gfl_plot_researcher.md)。

---

## 零、内外双核并列：人物考据全流程联网检索硬性纪律

> 完整协议见 [PROTOCOL_web_search.md](PROTOCOL_web_search.md)（原件 [`.agents/skills/gfl-lore-researcher/resource/web_search_protocol.md`](../.agents/skills/gfl-lore-researcher/resource/web_search_protocol.md)）。

1. **单体人物考据也必须“内外双核并列”与按议题一体协同**：外部联网检索与本地 `gfl_lore` 底账检索**同等重要、互为校准**，绝非“查不到才联网”。任何人物考据都必须按 `web_search_protocol.md` 在**起手并行或中段切入**联网（**严禁结论定型后末尾打卡泛搜，更严禁零联网直接结案**）；单靠本地碎片切片极易丢失角色情感温度与潜台词脉络，须**按议题分工、严禁拆成“纯本地（禁联网）”和“纯联网（禁查库）”两张皮**，主/子代理交替**以网促库、以库促网**。
2. **原子拆词必带社区厨力词**：采用 `[作品]+[角色/活动/章节]+[具体信息类型]` 组合，**必须包含社区厨力长文/情感解析词**（如 `NGA`、`知乎`、`PTT`、`性格 解析`、`指挥官 情感`、`人设 细节`），挖掘角色高光、梗与潜台词脉络。
3. **深读正文（唯一指定 `mcp__gfl_lore__fetch_web_page`，严禁 `web_fetch`）**：**严禁调用宿主内置的 `web_fetch` 工具**（无反检测与本地凭证，遇 NGA/知乎/B 站/PTT 必触发 403/验证码）；`web_search` 仅用于选靶，必须对高价值社区厨力解析/人物长评调用 **`mcp__gfl_lore__fetch_web_page(url, render_js="auto")`** 读取正文，严禁只看搜索摘要敷衍交卷；**无论主代理亲自检索还是派发子代理，调用与委托中均严禁出现 `web_fetch` 字样，必须同时指定 `mcp__gfl_lore__fetch_web_page` 与 `mcp__gfl_lore__interact_web_page` 并注明以下遇阻双分支**；**严禁向 `fetch_web_page` 传入搜索引擎/Grounding 重定向代理短链**（如 `vertexaisearch.cloud.google.com/grounding-api-redirect/`），应改用目标站点规范直链或按「站名 + 标题」重搜原站 URL 后再抓取。
4. **遇阻双分支（先看图交互，后换源追搜）**：① `blocked=True` 且 `needs_interaction=True`（附 `session_id` 与 100px 标尺截图）时，**先看图调用 `mcp__gfl_lore__interact_web_page`** 完成点击/拖拽/输入解锁正文（不设死轮次；纯文本无看图能力的代理直接跳过进入下一分支）；② `needs_interaction=False` 或确认无法解锁时，及时改词排除受阻域转向 IOP Wiki / `web.archive.org` 镜像 / 萌娘百科 / PTT 镜像 / 官方社区 / B 站专栏追搜。
5. **同行成果融合与原文/图文核验**：高质量社区厨力长文是资深玩家的**同行研究成果**，经 `fetch_context` 原文印证的洞察（同时按需用 `search_media` + `fetch_media_asset` 调图互证）应自然融进正文叙述（顺手附参考链接溯源）并以 `record_id` 夯实；未获原文明示的延伸推论自然标明“社区解析/假说”。**严禁**写成居高临下的打假或说教通告，仅用户主动求证传言或存在影响核心判断的硬事实偏差时平实补充一手口径。

---

## 一、跨作身份谱系五阶段重建与自动等价展开

在《少前》跨世纪宇宙中，同一人物常拥有战前民用编号、少前 1 枪械代号、麦戈拉云端映射名及少前 2 个人名多重身份。**严禁仅凭单一名字凭空想象或直接搜半截！**

### 1. 前置归并双步曲（Orient 阶段）
1. **实体归一化与自动等价组识别**：
   - 首调 `resolve_entities(names=[...])`：引擎已接入 `config/entity_equivalences.yaml`（覆盖 26 组跨作改名分裂实体如 `UMP9`↔`莱娜`、`G11`↔`米什缇`、`RO635`↔`洛贝拉`、`AK-12`↔`克莱妲`、`AN-94`↔`埃芙`、`AK-15`↔`威玛西娜`、`QBZ-191`↔`琼玖`、`AK-Alfa`↔`托洛洛`、`95式`↔`黛烟`、`97式`↔`绛雨`、`G36`↔`桑朵莱希`、`SPAS-12`↔`塞布丽娜`、`OTs-14`↔`闪电`等及 `克鲁格` 人物分类覆盖）。
   - **单侧输入即自动双边并联**：无论只传入枪名还是后期人名，`resolve_entities`、`browse_catalog(axis="entity")` 与 `search_lore(entity_ids=...)` / `list_open_cases(entity_id=...)` 均自动并联展开两侧全部 `equivalent_entity_ids` 召回；同时仍需核查未列在等价组中的特殊关联名（如 `RPK-16`↔`潘多拉`、`UMP40`↔`莱妮`、以及需严格区分的 `路易•休谟` 与 `亚瑟·休谟`）。
2. **三维目录跨作扫图**：对返回的 `entity_id` 调用 `browse_catalog(axis="entity", entity_id=...)` 及按需调用 `browse_catalog(axis="work", node_level="doc"|"section")` 清点各作关键出场章节与 `dossier_docs`。

### 2. 五阶段生命档案纵贯框架
任何完整人物传记或弧光剖析，均须沿五阶段纵轴核查是否有载（无载则明示空白）：
- **阶段一：前史素体出处与麦戈拉云端映射**：战前是何型号自律人形（IOP / 铁血 / 16LAB / 42LAB）？在《云图计划》2060–2063 麦戈拉中是否存在平行心智映射，彼时处于何种职业心态？
- **阶段二：《少前 1》主线战役与心智升级（MOD3）记忆**：入列格里芬/AR/404/忤逆小队的来龙去脉；哪些战役塑造了她的核心执念？（少前 1 **MOD3 心智升级回忆** 常保留平时对话绝不提及的心理转折点。）
- **阶段三：2064–2073 十年离散空白与流亡去向**：格里芬解散前后她如何与指挥官别离？十年间在黄区、人形社区、奏鸣曲乐团还是秘密小队度过？是否经历素体更换或心智迁移？
- **阶段四：《少前 2：追放》重逢、个人档案与尘烟记录**：十年后重逢时的敌我试探、信任重建与日常微变化；核实个人记录与尘烟日志补全了哪些十年缺口。
- **阶段五：跨世纪暗线与未解伏笔**：涉及 OGAS（丹德莱）、露尼西亚基因组、威廉（90wish→帕拉蒂斯）或三女神（洁芙缇/诺耶露）的角色，核查跨时代线索并必调 `list_open_cases(entity_id=...)`。

---

## 二、Agentic RAG 查询转换与 CRAG 人物取证协议

检索人物资料严格遵守**反 HyDE 纪律**，按以下六步转换推进并下发完整母目标至 `AGENT_gfl_lore_retriever.md`：
1. **原子拆解与五阶段切分**：分别针对上述五个生命阶段并发/串行构造检索切面；
2. **受控改写与模态分工**：
   - **常规与多词检索优先使用 `mode="hybrid"`**（`hybrid` 已同时融合词法 BM25 + 向量语义 + 重排）：
     * 台词/回忆细节/MOD3 关键句 → `search_lore(mode="hybrid", query_intent="factual_detail")`；
     * 整章弧光与个人档案全貌 → `search_lore(mode="hybrid", query_intent="macro_summary")`；
     * 人物关系网/师承/敌我转换 → `search_lore(mode="graph"|"hybrid", query_intent="entity_relation", entity_ids=[...])` 并读取 `bonus_signals.graph_paths` 桥接路径继续下一跳追踪；
     * 外文称呼/专有名词/特殊绰号对照 → `search_lore(mode="hybrid", query_intent="cross_lingual")`；
   - **`mode="lexical"` 仅限精确字面命中场景**：只查**单个精确专名、编号或已知逐字原句**（如 `"HKM4"`、`"NSC-68"`、`"瓦尔基丽"`）时由模型自主决定是否调用 `lexical`，**严禁把多词概念描述**（如 `"心智升级 回忆 想要被承认 抛弃"`）传给 `mode="lexical"`。
3. **Step-Back 与视觉指针**：遭遇低召回时调 `browse_catalog(axis="work", node_level="doc"|"section")` 定锚，留意 `cg_refs` 过场画面提示人物服饰/物件细节（按需调高 `canon_max_tier` 核对 `leak` 设定图及 `media_asset_detail`，输出时注明属废案/设定演进层）；
4. **CRAG 四态自检**：对子代理回传卡片核对 `crag_grade`（`Direct` / `Partial` / `Off-topic` / `Conflicting`），遇到 `Partial`/`Off-topic` 切模态重搜，遇到 `Conflicting` 必调 `fetch_context` 做三层认知状态剥离。

---

## 三、碎片化文本权重纪律与角色认知状态（Epistemic State）三层剥离

### 1. 四级信源权重阶梯（绝不反向倒挂）
1. **第一梯队（最高事实裁决权）**：主线战役与大型剧情活动剧本；
2. **第二梯队（高权威内部纵深）**：官方公式设定集人物档案、MOD3 心智升级回忆、《追放》尘烟与个人记录；
3. **第三梯队（语境受限真情流露）**：好感对话、誓约台词、基地闲聊与信件（严禁忽略所属作品时间切片）；
4. **第四梯队（严格限域，禁作主线正史定性）**：换装/皮肤剧情、跨 IP 联动客串、专属装备简注与愚人节番外；
5. **OOP 运行时标签反射**：严禁在提示词中静态写死动态标签值表，具体权限与版本警示始终以 `bonus_signals.tag_definitions` 与 `inspect_tag_registry` 为准。

### 2. 角色认知状态（Epistemic State）三层剥离法
1. **层一 — 客观事件事实层**：多方旁白、战地记录或物证交叉确证的客观经历；
2. **层二 — 角色当时主观认知/伪装层（Epistemic State）**：该角色彼时掌握的有限情报、出于保护或欺骗的反话，或受记忆屏障影响的失真认知。**一旦确认属角色主观认知局限（态二），严禁提交 `ADD_RETCON_LINK` 或改写数据库**，仅由 **LLM 决策调度层** 在正文与《临时处分与疑点披露栏》作临时处分；
3. **层三 — 第三人称评价侧写层**：他人视角描写必须显式注明“据某某视角的评价”。

---

## 四、多语原文精读、常见陷阱自检与双控沉淀

- **多语微调比对铁律**：核心性格转折或称谓变化，必调 `fetch_context(record_id=..., include_translations=True)` 按实际语境拉取足够前后文核对说话人、选项分支与中/日/英/韩敬语及称呼差异。
- **高频陷阱自检**：
  - *陷阱 A（只看后期名）*：虽有引擎自动等价并联，仍须确保五阶段覆盖 `gfl1`/`nc`/`gfl2` 全作档案；特别注意 **路易•休谟**（`person:person-路易•休谟` / Louis Hume）与 **亚瑟·休谟** 在底账中为不同人物，不可混同；
  - *陷阱 B（失忆/洗脑发言当吃书）*：按“态二角色主观认知”在《临时处分与疑点披露栏》说明，绝不改库；
  - *陷阱 C（皮肤联动当正史）*：标注第四梯队番外演出，绝不作为主线因果支撑。
  - *陷阱 D（敬语与称谓微变漏查）*：人物重逢时称呼变化必经 `fetch_context(include_translations=True)` 对照日/英/韩原文。
- **双控沉淀**：漏记高频别名 → `UPDATE_ALIAS`；证实分裂但未进等价表或需正式入库合并 → `MERGE_ENTITY`；悬案伏笔 → `UPSERT_OPEN_CASE`（严禁 `chunk_id`）；外部高可信线索 → `PROMOTE_DYNAMIC_LORE`（隔离态）。

### 标准人物双波次取证与职责导向协作
1. **第一波次（定锚与全作扫图）**：
   - 调用 `resolve_entities(["<追放名>"])`（由引擎自动等价并联两侧 `entity_id`）并调用 `browse_catalog(axis="entity", entity_id=...)` 与 `list_open_cases(entity_id=...)`；
2. **第二波次（按议题内外一体协作与自主补查）**：
   - 将五阶段断点拆解并下发 `gfl-lore-retriever`：细节/回忆/台词与整章档案优先 `mode="hybrid"`（分别配 `factual_detail` / `macro_summary`，**严禁多词传 `lexical`**），关系网用 `graph/entity_relation`；须**按议题分工（严禁拆成“纯本地/纯联网”两张皮）**，主/子代理交替**以网促库、以库促网**；**无论主代理或子代理，委托中均严禁含 `web_fetch` 字样，须同时指定 `mcp__gfl_lore__fetch_web_page` 与 `mcp__gfl_lore__interact_web_page`，并注明遇阻双分支**（`needs_interaction=True` 先看图调 `interact_web_page` 解锁、不设死轮次、纯文本代理跳过；`needs_interaction=False` 或确认无法解锁时及时改词换源追搜）；
   - 主代理自主决定是否派发子代理、如何分工以及何时亲自补查、抽检 `fetch_context`、执行 `CRAG` 认知剥离复核与综合裁决。

---

## 五、“活人感”与情感潜台词剖析五条红线

人物考据的终极目标不是交出一份冷冰冰的履历，而是还原一个在战火与离散中真实活过、痛过、嘴硬过的角色。撰写人物考据必须严格死守以下 5 条红线：

1. **禁用“HR 履历腔 / 百科腔”黑名单**：
   - **严禁**只靠“身份演变表 + 编年大事记 + 关系对照表”交卷；
   - **严禁**用“上下级→合作方”“职业性敌意”“情绪价值”“性格立体”“成长弧光”“傲娇外壳”等空洞抽象词一笔带过，每一个判断都必须落实到**具体行为、场景与画面细节**（她在哪个瞬间说了什么、手里做了什么动作、回避了什么眼神）。
2. **表里反差与心理防线（铠甲 vs 软肋）**：
   - 必须正面拆解角色**“嘴上怎么说、行动怎么做、内心真正在怕什么或渴望什么”**——她用来保护自己的那层毒舌、骄傲、冷漠或完美主义“铠甲”下，究竟藏着哪道被抛弃、无力感、愧疚或渴望被确认的“软肋”与守护欲。
3. **原声台词 + 潜台词“翻译”**：
   - 对核心转折场景（背叛、重逢、醉酒、诀别、契合度/誓约记录、MOD3 记忆碎片）必须通过 `fetch_context` 精读完整上下文，**在报告中直接贴出带停顿、省略号或反问的原声台词，并紧跟一句拆解她真正没说出口的潜台词**。
4. **必抓“不体面的小动作与破防瞬间”**：
   - 每篇人物考据至少提炼 **2–3 个**最能体现“活人感”的私人细节或反常瞬间（如醉酒失态、口是心非的别扭、不肯放下的执念小习惯、暗中护短或被戳中痛处时的突然沉默），结合过往遭遇讲透她为什么会这么做。
5. **贴近角色处境的叙事视角（事实客观、画像有温度）**：
   - 事实裁决、五阶段时间线、`record_id` 锚点与末尾《临时处分与疑点披露栏》保持**绝对客观与克制**；
   - 性格画像与对指挥官的情感弧光段落，**禁用“该角色表现出……”的冷冰冰说明书句式**，改为贴着角色当时的处境与心境推演其心理逻辑，写出资深玩家真正懂她、有血有肉的质感。
6. **高信息密度与反凑字数红线**：
   - **严禁**把同一组事实在多个表格和披露栏里反复复读，追求高信息密度；
   - 正文聚焦有血有肉的因果推进、关键原声与潜台词、以及经一手原文印证的深度视角与情感脉络；末尾《临时处分与疑点披露栏》严格精简为紧凑要点列表（只写本轮真实存在的矛盾、留白与告警，禁写套话免责声明）。

---

## 六、按需加载专题宪章（`resource/`）
- 遇矛盾与角色认知偏差时 → 必读 [`.agents/skills/gfl-character-researcher/resource/four_state_contradiction.md`](../.agents/skills/gfl-character-researcher/resource/four_state_contradiction.md)
- 遇写口提案、Agentic RAG 细节或疑似外部注入文本时 → 必读 [`.agents/skills/gfl-character-researcher/resource/tools_and_ooda_guide.md`](../.agents/skills/gfl-character-researcher/resource/tools_and_ooda_guide.md)
- 撰写最终答复前 → 必读 [`.agents/skills/gfl-character-researcher/resource/report_template.md`](../.agents/skills/gfl-character-researcher/resource/report_template.md)
