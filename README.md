# bee-sting-system (蜂针系统)

**语言 / Language**: **简体中文** | [English](README.en.md)

### 少女前线系列 AI 剧情考据助手 | Girls' Frontline Franchise AI Lore & Story Research Assistant

> **“蜂针”（Bienenstich / Bee Sting）**——原为《少女前线》中前东德国家安全局（Stasi / 史塔西）情报系统代号。
> 
>   
> 
> 本系统以此命名，是一套专为《少女前线》全宇宙世界观（《少女前线》《少女前线2：追放》《云图计划》《逆向坍塌：面包房行动》）打造的 **Agentic RAG 私有 AI 剧情考据与文献研判助手**。
> 
>   

系统针对虚构作品宏大叙事（1200+ 万字剧情、200+ 人物角色、跨越 1905–2112 编年史、多版本设定冲突与吃书现象）的考据痛点，基于 **Model Context Protocol (MCP)** 协议构建，采用**纵向四层控制链**与**三支柱混合检索架构**，解决传统 AI 在长篇剧情考据中“宏观失明、微观胡诌、代词失焦、缺乏情感反差与见木不见林”的问题。

  

## 目录

- [第一部分：面向普通用户（安装与使用指南）](https://www.google.com/search?q=%23%E7%AC%AC%E4%B8%80%E9%83%A8%E5%88%86%E9%9D%A2%E5%90%91%E6%99%AE%E9%80%9A%E7%94%A8%E6%88%B7%E5%AE%89%E8%A3%85%E4%B8%8E%E4%BD%BF%E7%94%A8%E6%8C%87%E5%8D%97)
    
    - [1. 快速开始（5步开箱即用）](https://www.google.com/search?q=%231-%E5%BF%AB%E9%80%9F%E5%BC%80%E5%A7%8B5%E6%AD%A5%E5%BC%80%E7%AE%B1%E5%8D%B3%E7%94%A8)
        
    - [2. 核心功能亮点](https://www.google.com/search?q=%232-%E6%A0%B8%E5%BF%83%E5%8A%9F%E8%83%BD%E4%BA%AE%E7%82%B9)
        
    - [3. FAQ / 常见问题解答](https://www.google.com/search?q=%233-faq--%E5%B8%B8%E8%A7%81%E9%97%AE%E9%A2%98%E8%A7%A3%E7%AD%94)
        
- [第二部分：面向开发者（架构设计与核心机制）](https://www.google.com/search?q=%23%E7%AC%AC%E4%BA%8C%E9%83%A8%E5%88%86%E9%9D%A2%E5%90%91%E5%BC%80%E5%8F%91%E8%80%85%E6%9E%B6%E6%9E%84%E8%AE%BE%E8%AE%A1%E4%B8%8E%E6%A0%B8%E5%BF%83%E6%9C%BA%E5%88%B6)
    
    - [1. 架构总览与纵向四层控制链](https://www.google.com/search?q=%231-%E6%9E%B6%E6%9E%84%E6%80%BB%E8%A7%88%E4%B8%8E%E7%BA%B5%E5%90%91%E5%9B%9B%E5%B1%82%E6%8E%A7%E5%88%B6%E9%93%BE)
        
    - [2. 横向五类数据资产与信源分级](https://www.google.com/search?q=%232-%E6%A8%AA%E5%90%91%E4%BA%94%E7%B1%BB%E6%95%B0%E6%8D%AE%E8%B5%84%E4%BA%A7%E4%B8%8E%E4%BF%A1%E6%BA%90%E5%88%86%E7%BA%A7)
        
    - [3. 核心机制深度拆解](https://www.google.com/search?q=%233-%E6%A0%B8%E5%BF%83%E6%9C%BA%E5%88%B6%E6%B7%B1%E5%BA%A6%E6%8B%86%E8%A7%A3)
        
    - [4. 项目目录结构](https://www.google.com/search?q=%234-%E9%A1%B9%E7%9B%AE%E7%9B%AE%E5%BD%95%E7%BB%93%E6%9E%84)
        
    - [5. 数据编译与入库管线](https://www.google.com/search?q=%235-%E6%95%B0%E6%8D%AE%E7%BC%96%E8%AF%91%E4%B8%8E%E5%85%A5%E5%BA%93%E7%AE%A1%E7%BA%BF)
        
- [第三部分：致谢清单](https://www.google.com/search?q=%23%E7%AC%AC%E4%B8%89%E9%83%A8%E5%88%86%E8%87%B4%E8%B0%A2%E6%B8%85%E5%8D%95)
    
- [第四部分：版权与同人免责声明](https://www.google.com/search?q=%23%E7%AC%AC%E5%9B%9B%E9%83%A8%E5%88%86%E7%89%88%E6%9D%83%E4%B8%8E%E5%90%8C%E4%BA%BA%E5%85%8D%E8%B4%A3%E5%A3%B0%E6%98%8E)
    

## 第一部分：面向普通用户（安装与使用指南）

### 1. 快速开始（5步开箱即用）

蜂针系统内置了跨平台一键部署脚本 `scripts/bootstrap.py`，支持 Windows / macOS / Linux，无需手动配置复杂的数据库或环境变量。

  

#### 步骤一：克隆代码仓库

打开终端或 PowerShell，克隆本项目代码并进入根目录：

  

Bash

```
git clone https://github.com/La-Rencontre/bee-sting-system.git
cd bee-sting-system
```

#### 步骤二：一键下载官方底账数据（静态卡带与媒体包）

运行数据引导脚本，自动从 GitHub Release 下载官方剧情卡带（约 612 MB）及可选内容寻址媒体包（约 575 MB），校验 SHA-256 并解压至 `cartridges/official_canon/`：

  

Bash

```
# 全量下载核心底账 + 媒体图片包
uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system

# （可选）若硬盘紧张，可添加 --core-only 仅下载纯文本底账（约 612MB，不含图片）
# uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --core-only
```

#### 步骤三：一键下载本地 4B 边车模型权重

系统使用本地 4B 模型执行超低延迟的密集向量嵌入（Embedding）与语义重排（Reranker），无需消耗外部 API Token。国内用户可添加 `--mirror` 自动使用 HuggingFace 镜像源：

  

Bash

```
uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --mirror
```

#### 步骤四：安装依赖与浏览器内核

一键同步 Python 依赖并安装 Playwright Chromium 浏览器内核（用于外部社区长文反爬深读）：

  

Bash

```
uv run --no-project python scripts/bootstrap.py deps
```

#### 步骤五：启动边车、一键体检并运行

1. **启动本地 4B 推理边车**（Windows 环境自动通过 PowerShell 启动后台 `llama-server` 实例）：
    
    Bash
    
    ```
    uv run python scripts/local_inference/sidecar.py start
    ```
    
2. **运行一键健康检查**（验证卡带、模型、边车服务、浏览器内核全部就绪）：
    
    Bash
    
    ```
    uv run python scripts/bootstrap.py doctor
    ```
    
3. **在客户端接入 MCP 服务**： 蜂针系统提供标准的 Model Context Protocol (MCP) 服务。可在 Cursor、Claude Desktop、DSH 或 Windsurf 中直接配置接入。
    
    _以 **Claude Desktop** 配置为例（`config.json`）：_
    
    JSON
    
    ```
    {
      "mcpServers": {
        "bee-sting-lore": {
          "command": "uv",
          "args": [
            "--directory",
            "C:/bee-sting-system",
            "run",
            "gfl-mcp-server"
          ]
        }
      }
    }
    ```
    

### 2. 核心功能亮点

|**核心能力**|**解决什么痛点**|**AI 怎么做到的**|
|---|---|---|
|**三支柱混合检索**|只查碎片容易断章取义，宏观演变答不上来|融合 **Pillar 1 目录与编年史**、**Pillar 2 语境强化密集向量**、**Pillar 3 跨章关联图谱**，兼顾微观台词精准定位与百年宏观演变。|
|**4B 本地双边车**|传统 RAG 重排慢、多跳召回大量冗余文本|边车 `18081` 跑嵌入，`18082` 跑 Reranker 重排，实现“载荷与路标分离”，只喂高浓度干货，上下文开销降低 70%。|
|**网页实时深读**|本地底账没有最新的社区考据与版本解读|使用 `mcp__gfl_lore__fetch_web_page` 驱动无头浏览器抓取 NGA、IOP Wiki、PTT 等高质量长文，实现交互换源与深度互喂。|
|**人物“活人感”考据**|人工智能回答角色像念履历，干瘪无情|**反 HR 履历腔宪法**：挖掘铠甲与软肋（表里反差）、原声台词潜台词剖析、私人情感破防细节，呈现饱满复杂的人性。|
|**四态矛盾临时处分**|官方吃书、视角差、吃书罗生门导致逻辑崩塌|AI 不强行“圆逻辑”，而是分级为已确诊吃书、视角偏差、叙事裂隙、信源冲突，在正文中列出多重视角并挂牌《疑点披露栏》。|
|**gfl-admin 双控审签**|自动入库污染底账，或人工手动录入太繁琐|引入 `propose_mutation` 暂存提案。审核员运行 `uv run gfl-admin review` 命令行即可一键对比 Diff、一键批准原子落库。|

### 3. FAQ / 常见问题解答

#### Q1：运行本地双 4B 模型需要什么配置？显卡要求高吗？

- **GPU 运行（推荐）**：NVIDIA 独立显卡（显存 $\ge 4\text{ GB}$ 即可，双模型 GGUF 仅占用约 $2.8\text{ GB}$ 显存，推理速度极快）。
    
- **CPU 运行**：若无独立显卡，`llama-server` 会自动回退至 CPU 推理，系统内存 $\ge 16\text{ GB}$ 即可平稳运行。
    

#### Q2：国内网络下载卡带和模型遇到超时/报错怎么办？

- 在执行下载模型时，**务必添加 `--mirror` 参数**（例如 `uv run ... scripts/bootstrap.py models --mirror`），这会自动将 HuggingFace 终结点切换至国内高速镜像。
    
- 静态数据包如果因网络波动中断，支持断点续传。也可在浏览器手动下载 Release 附件解压至 `cartridges/` 目录。
    

#### Q3：启动时提示 `llama-server` command not found？

- `llama-server` 是 `llama.cpp` 的推理服务程序。
    
- Windows 用户：系统会自动下载预编译二进制包或通过 PowerShell 调度；
    
- macOS 用户：推荐运行 `brew install llama.cpp`；
    
- Linux 用户：通过系统包管理器安装或从 llama.cpp Release 页面下载放入环境变量 `PATH`。
    

#### ~~Q4：如何让 AI 调阅隔离区废案或泄露档案（Tier 40）？~~（已支持自动调阅）

- ~~默认状态下，系统出于信源防污染原则，检索范围限制为 `canon_max_tier=30`（官方正史与出版设定集）。~~
    
- **已支持自动调阅**：当考据涉及未实装草稿、解包废案或 53 张战役态势图时，AI 会自主决定在当轮调高 `canon_max_tier=40` 跨层调阅，无需人工开启授权；回答时仍会自动显式标注为《隔离区废案/非正史演进》。当然，你也可以在对话中直接指示对照隔离区废案。
    

#### Q5：如何添加我自己的私人考据笔记或外部资料？

系统支持**与 LLM 对话交互动态入库**与**本地文件扫描入库**两种方式：

1. **与 LLM 对话交互实现动态入库（推荐）**：直接把网页链接或本地文档交给考据助手发起入库提案，随后在终端审批即可。

   **提示词实例**：
   > `请将[URL/文档]动态入库，利用你的原生多模态能力读图并进行简单描述。`

2. **本地文件批量扫描入库**：将你的 Markdown 笔记或 TXT 文档放入 `data/private_notes/` 目录。
    
3. **运行命令行审批工具确认落库**：
    
    ```bash
    uv run gfl-admin review
    ```
    
    工具将自动扫描提案与新笔记、生成向量索引与实体别名关联，审批通过后安全合流至私有考据空间（Tier 50），考据助手即可当即调阅。


#### Q6：网页抓取使用的是什么工具？能否改用本机第三方 fetch 工具？

- 本工具**默认禁用宿主原生 fetch 工具**（例如无反检测与本地凭证的 `web_fetch`），统一使用内置的 `mcp__gfl_lore__fetch_web_page` 工具（配合 `interact_web_page`）进行网页抓取，以绕过 NGA、IOP Wiki、PTT、知乎等站点的反爬措施。
    
- 若你确实需要使用本机安装的第三方 fetch 工具，请在给 AI 的提示词中**显式指定**。


#### Q7：如何进行简单的本地 RAG 查询测试？

- 可以直接利用项目内置的 `scripts/eval/simple_rag_ab.py` 脚本进行简单 RAG 查询测试，在终端运行：

  ```bash
  uv run python scripts/eval/simple_rag_ab.py
  ```
    

## 第二部分：面向开发者（架构设计与核心机制）

### 1. 架构总览与纵向四层控制链

蜂针系统摒弃了传统 Agentic RAG “将所有工具塞给 LLM、任其盲目遍历”的混乱模式，设计了**纵向四层控制链**，实现“指挥权层层下放、读写物理分离、数据单向投影”。

  

```
+----------------------------------------------------------------------------------+
|                             人类治理层 (Human Governance)                        |
|                     AGENTS.md / SKILL.md / 底账变更双控终审 (gfl-admin)          |
+----------------------------------------------------------------------------------+
                                         | 战略宪法 & 双控审签
                                         v
+----------------------------------------------------------------------------------+
|                          LLM 决策调度层 (Orchestration & Decision)               |
|             主代理 (意图/OODA/处分) <===> 考据/数据子代理 (结构化证据卡回传)      |
+----------------------------------------------------------------------------------+
                                         | 混合查询 / Bonus路标回传
                                         v
+----------------------------------------------------------------------------------+
|                           RAG 检索与索引层 (Retrieval & Indexing)                |
|  Pillar 1: 目录摘要(FTS5) | Pillar 2: 密集向量(LanceDB) | Pillar 3: 关联图谱(HippoRAG) |
|                     Web 实时深读 (Playwright) | 4B Local Reranker                |
+----------------------------------------------------------------------------------+
                                         | 只读挂载 / 隔离查询
                                         v
+----------------------------------------------------------------------------------+
|                         数据库持久化底账层 (Immutable Canon Ledger)              |
|   Official Canon (Tier 10) | Artbook (Tier 20) | Leak (Tier 40) | Private (Tier 50) |
+----------------------------------------------------------------------------------+
```

系统完整架构全景图如下：

  

_(注：系统控制链与数据流正交全景，详见下图)_

  

### 2. 横向五类数据资产与信源分级

底账采用**严格的信源分级数字体系（Canon Tier）**，杜绝多信源混杂引发的设定污染：

  

|**信源等级**|**英文代号**|**数据范畴**|**RAG 访问控制与默认可见性**|
|---|---|---|---|
|**Tier 10**|`official_canon`|《少前1》《少前2》《云图计划》《逆向坍塌》游戏内主线、活动剧本、人形履历、机密档案|**默认核心层**：全局最高权威，不可变事实。|
|**Tier 20**|`artbook`|官方出版《艺术设定集 1 / 2 / 3》、机密文件 OCR 精校本|**默认核心层**：官方公开出版口径。|
|**Tier 25**|`bakery_legacy`|早期旧作（2013 原版《面包房少女》）及历史底档|**默认核心层**：历史演进参考。|
|**Tier 30**|`canon_max_tier`|默认检索可见性上限阈值（屏蔽 30 以上的所有废案噪声）|**安全分水岭**：防止未核验内容混淆正史。|
|**Tier 40**|`leak`|内部解包废案、未实装剧情、早期废弃草稿、53 张战役态势图|**隔离层**：需 AI 显式指定 `canon_max_tier=40` 读取，输出须打标。|
|**Tier 50**|`private_notes`|社区深度考据长文、用户私有研究笔记、动态外部补充|**隔离层**：专有空间隔离，不污染官方底账。|
|**隔离悬案**|`unresolved_cases`|独立悬案观察簿：跨作逻辑裂隙、疑似吃书挂牌、长线未回收伏笔|**独立旁挂表**：仅作追踪记录，不改变正史状态。|

### 3. 核心机制深度拆解

#### ① 三支柱检索机制 (Three-Pillar Retrieval)

为解决“只用向量查出碎片段落、只用词法无法处理同义词、宏观全貌丢失”的痛点：

  

- **Pillar 1 · 目录摘要与时间轴索引 (Summary Index)**: 在 SQLite 中基于 FTS5（内置自定义分词与别名映射表）构建 `时间轴 (1905-2112) - 实体轴 (人形/阵营/古物) - 书册轴 (408册章节树)` 三维倒排索引。AI 可通过 `get_lore_overview` 宏观定位剧情跨度，再向下钻取。
    
- **Pillar 2 · 语境增强密集向量检索 (Contextual Retrieval)**: 切片阶段（Chunking）引入 Anthropic Contextual Retrieval 范式：对每行台词/文本前置注入 `[作品/章节][时间锚点][在场人物][核心前情]` 80 字前缀，解决“她拿起了枪”等代词失焦问题，通过 LanceDB 进行语义匹配。
    
- **Pillar 3 · 跨章关联图谱 (HippoRAG / NetworkX)**: 离线抽取实体三元组，在查询时通过 Personalized PageRank (PPR) 计算，一跳拉出跨越 3 个大版本、隐藏在不同活动中的隐蔽人物交集（如“威廉 - 莱娅 - 塌缩液 - 盐湖城”的多跳关联）。
    

#### ② 本地双 4B 边车推理设计 (Dual-Sidecar GGUF)

在本地宿主中并行运行两个 `llama-server`（基于轻量化 GGUF 量化模型）：

  

- **端口 18081 (Embedder)**: `Qwen2.5-4B-Instruct-GGUF`（或 `bge-m3`）负责极速密集向量编码，对查询词执行实体别名扩展。
    
- **端口 18082 (Reranker)**: `Qwen2.5-4B-Reranker-GGUF`（或 `bge-reranker-v2-m3`）对初筛的 50 个切片执行高精度跨语境重排，滤除 80% 噪音，提炼出前 10 个高纯度证据卡。
    
- **载荷与路标分离 (Separation of Payload & Signpost)**: RAG 仅向 LLM 决策层返回高密度台词正文（Payload）与带 `record_id` 的坐标路标（Signpost），避免膨胀上下文。
    

#### ③ 4态矛盾处置模型 (4-State Contradiction Engine)

AI 考据不追求机械“圆逻辑”，而是将矛盾归为 4 态：

  

1. **已确诊官方吃书**: 底账标记 `superseded_by: new_record_id`，保留新旧差异对比。
    
2. **视角偏差（不可靠叙事）**: 比如角色的陈述差异，AI 识别为“角色认知局限/情报战”，分视角列出原文。
    
3. **叙事裂隙（疑似伏笔或暗吃书）**: AI 总结可能推论，生成提案存入 `unresolved_cases` 观察簿。
    
4. **信源层级冲突**: 官方正史 > 设定集 > 废案，AI 严格按权重裁决，并在报告末尾附《临时处分与疑点披露栏》。
    

#### ④ 双控写通道与幂等暂存 (Dual-Control Write Gate)

底层数据库对 MCP 工具为**物理只读挂载**（`mode=ro`）。任何写入变更均无法由 AI 直接篡改：

  

1. AI 调用 `propose_mutation(action, doc_id, payload)` 生成增量提案。
    
2. 提案原子落入 `data/staging.db` 的 `mutation_proposals` 暂存表，附带 `idempotency_key` 杜绝网络重试引发的重复入库。
    
3. 审核员运行 `gfl-admin review` 查看 Diff。
    
4. 人工批准（Approved）后，方可由管理员签名写入 `official_canon` 或 `private_notes`，确保底账绝对神圣不可侵犯。
    

### 4. 项目目录结构

Plaintext

```
bee-sting-system/
├── .agents/                       # Antigravity 运行规范与智能体配置
│   ├── skills/                    # 专职考据技能定义（plot/character/curator）
│   ├── rules/                     # 考据宪法、防注入协议、工具白名单
│   └── mcp_config.json            # MCP 宿主接入配置
├── cartridges/                    # 只读卡带存储区
│   ├── official_canon/            # 官方底账（ledger.db, vectors.lance, hipporag/）
│   └── README.md                  # 数据说明与解压挂载引导
├── config/                        # 配置文件模板
│   ├── spaces.example.yaml        # 多空间挂载配置模板
│   ├── sources.example.yaml       # 外部爬取站点配置模板
│   ├── inference.example.yaml     # 4B 本地推理边车配置模板
│   └── entity_equivalences.yaml   # 跨四作角色/势力别名归一化词典
├── data/                          # 动态数据运行区
│   ├── private_notes/             # 私有考据笔记与外部转正库 (.gitkeep)
│   └── staging.db                 # 双控写通道暂存数据库
├── docs/                          # 系统核心架构与操作指南
│   ├── SKILL_gfl_character_researcher.md
│   ├── SKILL_gfl_plot_researcher.md
│   ├── AGENT_gfl_lore_retriever.md
│   └── deployment_cross_platform.md
├── models/                        # 本地 4B 推理边车模型存放区 (GGUF)
├── packages/                      # 核心源码包 (分层高内聚)
│   ├── compiler/                  # 数据编译与抽取管线 (M3/ETL/卡带打包)
│   ├── engine/                    # 三支柱检索引擎、别名归一、4B 嵌入与重排
│   └── mcp_server/                # FastMCP 服务端、gfl-admin 审签 CLI、网页探针
├── scripts/                       # 运维、引导与本地边车脚本
│   ├── bootstrap.py               # 一键引导脚本 (data/models/deps/doctor)
│   ├── build_agents_skeleton.py   # 骨架重编与一致性核验脚本
│   └── local_inference/           # 4B 边车启动/管理脚本 (sidecar.py)
├── tests/                         # 自动化测试套件 (覆盖检索、Rerank、冷启动与双控)
├── pyproject.toml                 # uv 项目配置
└── README.md                      # 本文档
```

### 5. 数据编译与入库管线

如果你需要为新活动剧情重新编译卡带，或者导入自定义解包数据，系统提供了完整的离线 ETL 编译链（位于 `packages/compiler`）：

  

```
[原始剧本 TXT/JSON] ---> compiler.extractors (清洗、断句、前缀增强)
                            |
                            v
                    compiler.m3 (Phase 0-4 增量流水线)
                            |
  +-------------------------+-------------------------+
  |                         |                         |
  v                         v                         v
[ledger.db]            [vectors.lance]          [hipporag/]
SQLite 倒排 & 编年史     LanceDB 4B 密集向量      NetworkX 知识图谱
```

1. **增量解析**：
    
    Bash
    
    ```
    uv run python -m gfl_compiler.ingest.incremental_m3 --source-dir raw_data/new_event/
    ```
    
2. **重构向量与图谱索引**：
    
    Bash
    
    ```
    uv run python -m gfl_compiler.m3.stage3_embed --db-path data/staging.db
    uv run python -m gfl_compiler.m3.stage4_cartridge --output-dir cartridges/official_canon/
    ```
    

## 第三部分：致谢清单

本项目的诞生与数据完整性离不开以下团队、平台及社区研究者的无私奉献，特此致以最崇高的敬意：

  

1. **艾莫号图书馆 ([elmolibrary.com](https://elmolibrary.com/#))** 感谢艾莫号图书馆团队长期以来对《少女前线》《云图计划》《少前2：追放》《逆向坍塌：面包房行动》海量剧本文献的完整收录、精心分类整理与开放下载接口。本项目底账的核心台词、章节树、机密档案与角色档案元数据均基于艾莫号图书馆公开数据处理编译。
    
2. **《少女前线世界观补全计划》([time.graphics/line/686540](https://time.graphics/line/686540))** 感谢格里芬匿名版及世界观补全计划编纂组。其梳理的 1905–2112 年《少女前线》世界观宏大编年史、关键战役脉络与文档时间轴，为本项目 Pillar 1 时间轴索引提供了坚实、精准的史料基座。
    
3. **少女前线玩家社区与考据同行** 感谢 NGA 16LAB 研究院、IOP Wiki、贴吧考据组、PTT 少女前线板及 B 站剧情考据创作者们多年来沉淀的数百万字剧情分析、版本隐喻拆解与人物弧光剖析。你们的考据洞察赋予了本系统理解“角色温度与情感反差”的深层灵魂。
    

## 第四部分：版权与同人免责声明

### 1. 软件许可证

本项目软件代码、索引算法、MCP 服务端及工具链采用 **[MIT License](https://www.google.com/search?q=LICENSE)** 开源。

### 2. 著作权与免责声明

- **知识产权归属**：
    
    《少女前线》《少女前线2：追放》《云图计划》《逆向坍塌：面包房行动》等作品中的世界观设定、角色名称、剧情台词、插画美术及关联文本文献之著作权与商标权，**完整归属于上海散爆网络科技有限公司（Sunborn Network / MICA Team）及其关联权利方**。
    
- **非商用同人性质**：
    
    本项目为**纯粹的 ACG 同人研究、世界观考据与开源技术探索项目**，不具有任何商业盈利性质，不提供任何商业化服务。
    
- **免责条款**：
    
    底账中收录的文本内容仅供同人剧情考据与学术研判参考，不代表官方最终解释权。如权利方认为本项目特定内容涉及侵权，请联系维护者进行处理。