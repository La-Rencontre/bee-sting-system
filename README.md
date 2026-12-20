# bee-sting-system（蜂针系统）

**语言 / Language**：**简体中文** | [English](README.en.md)

### 少女前线系列 AI 剧情考据助手 | Girls' Frontline Franchise AI Lore & Story Research Assistant

> **“蜂针”（Bienenstich / Bee Sting）**——原为《少女前线》中前东德国家安全局（Stasi / 史塔西）情报系统代号。
>
> 本系统以此命名，是一套专为《少女前线》全宇宙世界观（《少女前线》《少女前线2：追放》《云图计划》《逆向坍塌：面包房行动》）打造的 **Agentic RAG 私有 AI 剧情考据与文献研判助手**。

系统针对超长篇虚构作品考据的核心痛点（**2,260+ 万字**语料、**1,227 篇**活跃文献、跨越 **1905–2112** 编年史、多作更名等价与官方吃书），基于 **Model Context Protocol (MCP)** 构建，采用**纵向四层控制链**与**三支柱混合检索架构**，彻底解决传统 AI 在剧情考据中“宏观失明、微观胡诌、代词失焦、人物像 HR 履历表、漏看最新社区长文”等问题。

> **新手快捷通道：直接让 AI 帮你完成部署！**
> 如果你是第一次接触 `uv`、MCP 或本地模型，完全不需要手动逐条排错——只需把本仓库链接 `https://github.com/La-Rencontre/bee-sting-system` 发送给 **Antigravity、Claude Code、Cursor、Windsurf、DSH** 等支持终端的 AI 工具，直接粘贴下面这段提示词，让 AI 依照本 README 自动替你完成克隆、拉包、装依赖、配显卡边车与自检：
>
> ```text
> 请阅读 https://github.com/La-Rencontre/bee-sting-system 的 README.md，帮我把该项目完整部署到本机（目录例如 C:\bee-sting-system 或 ~/bee-sting-system），根据我当前的操作系统和显卡自动选择合适的 llama-server 后端与模型档位，完成数据下载、依赖安装、边车启动与 doctor 体检，最后帮我生成 MCP 客户端配置。
> ```

> **当前底账版本：`v1.1.0`（2026-12）更新亮点**
> - **数据层更新**：
>   - 收录至《少前2：追放》三周年主线 **《天命终轨·上篇》**、活动 **《直播重连世界海》**、角色档案 **卡萝 / 莉丝贝特** 及 8 篇剧情修订；
>   - 全量补录 **57 篇**官方机密情报与世界观原件（含《斯洛伐克盐矿勘测报告 / 芬布尔行动 / AH0001》《RE032 号案件记录 / 索科洛夫》《利沃夫暴动 / STR-03A482》及 4 张科学家参考卡，标注社区转录溯源）；
>   - 全量补提 ElmoLibrary **720 条**高价值图鉴与简介（《追放》武器图鉴 194 条、敌方图鉴 274 条、《少前1》敌方图鉴 249 条、及 `doll_meta` 缺失的莉丝贝特与男/女指挥官官方简介 3 条）；
>   - 完成《官方设定集 1/2/3》原地无损 OCR 校修（14 处标题 + 312 处正文确定性错字修复，`塌液`/`EILD`/`愧圖`/`一一` 等残词清零，全部引用锚点 100% 保留）；
>   - 全量底账规模：**1,227 篇**活跃文献 / **536,244** 条原生单元 / **41,973** 条 P1 切片（**39,606** 条 `Qwen3-Embedding-4B` 三视角向量切片）/ **12,563** 条章节树向量 / **71,176** 个 HippoRAG 2 图谱节点（**471,481** 条边、**108,228** 条 OpenIE 三元组）/ **4,334** 张审签媒体 + **53** 张战役态势图 / **28 组**跨作角色等价展开（新增 `卡萝 ↔ MDR`、`莉丝贝特 ↔ Kar98k`）。
> - **脚本与引擎层更新**：
>   - 跨平台统一推理边车（`sidecar.py` + `inference_config.py`），自动探测 **CUDA / Metal / ROCm / Vulkan / CPU / Remote API** 与实测空闲显存，自动切换 `full` / `balanced` 档位（8 GB 独显双模型全 GPU 不爆共享显存）；
>   - 检索精排增强：中文疑问词停用清洗、无空格复合句实体解析、显式实体锚定护栏，以及 `brief_lore` 强命中低分噪声自动裁切；
>   - 本地验证台 `scripts/eval/simple_rag_ab.py` 新增 `--workspace`（直查工作态）、`--query ":brief ..."`、未发布工作态领先提醒与 `--no-sidecar` 纯词法模式；
>   - 离线编译管线升级：统一 `JsonLlmRunner`（Vertex / OpenAI-Compat / Offline Batch）、`h2` 哈希纯增量 Colab 4B 向量编码、`elmo_extras.py` 复用图鉴提取器，以及 `release_cartridge.py` 一键门禁与双 `.tar.zst` 防套娃发布。

---

## 目录

- [第一部分：面向普通用户（从零部署与使用指南）](#第一部分面向普通用户从零部署与使用指南)
  - [1. 硬件档位与前置准备](#1-硬件档位与前置准备)
  - [2. 快速开始（6 步开箱即用）](#2-快速开始6-步开箱即用)
  - [3. 常用脚本参数调节速查（边车 / 后端 / 测试台）](#3-常用脚本参数调节速查边车--后端--测试台)
  - [4. 日常使用与常用提示词示例](#4-日常使用与常用提示词示例)
  - [5. 核心功能亮点](#5-核心功能亮点)
  - [6. FAQ / 常见问题解答](#6-faq--常见问题解答)
- [第二部分：面向开发者（架构设计与编译管线）](#第二部分面向开发者架构设计与编译管线)
  - [1. 架构总览与纵向四层控制链](#1-架构总览与纵向四层控制链)
  - [2. 横向五类数据资产与信源分级](#2-横向五类数据资产与信源分级)
  - [3. 核心机制深度拆解](#3-核心机制深度拆解)
  - [4. 项目目录结构](#4-项目目录结构)
  - [5. 增量静态入库与发版管线（v1.1.0）](#5-增量静态入库与发版管线v110)
- [第三部分：致谢清单](#第三部分致谢清单)
- [第四部分：版权与同人免责声明](#第四部分版权与同人免责声明)

---

## 第一部分：面向普通用户（从零部署与使用指南）

### 1. 硬件档位与前置准备

#### 前置软件（仅需 3 项）
1. **Git**（用于克隆仓库）；
2. **[uv](https://docs.astral.sh/uv/)**（Python 包与虚拟环境管理器，会自动拉取兼容 Python 版本，无需手动折腾 Conda/Python）；
3. **`llama-server`**（来自 `llama.cpp`，负责本地向量编码与重排；若全部走远程兼容 API 可跳过）：
   - **Windows（NVIDIA 显卡强烈推荐 CUDA 版）**：前往 [llama.cpp Releases](https://github.com/ggml-org/llama.cpp/releases) 下载官方 **CUDA 12.x** 压缩包（RTX 50 / Blackwell 请选 CUDA 12.8+），解压到任意无中文路径（如 `bin/llama-cuda/`）并在 `config/inference.local.yaml` 填入 `runtime.llama_server_path`。若暂时图省事，也可先用 `winget install ggml.llamacpp`（默认为 Vulkan 通用版，AMD/Intel 核显也可用）；
   - **macOS（Apple Silicon 自动走 Metal）**：`brew install llama.cpp`；
   - **Linux**：从系统包管理器安装，或从 `llama.cpp` Releases 下载 CUDA / ROCm / Vulkan 预编译版。

#### 本地推理档位对照（默认 `--profile auto` 自动按实测空闲显存选择）

| 档位 (`profile`) | 本地模型组合（GGUF） | 建议空闲显存 / 内存 | 适用设备 |
| --- | --- | --- | --- |
| **`full`** | `Qwen3-Embedding-4B` + `Qwen3-Reranker-4B` | 独显空闲显存 **≥ 6.2 GB** | 12 GB / 16 GB+ 独立显卡或 Apple Silicon 统一内存 |
| **`balanced`**（8 GB 笔记本推荐） | `Qwen3-Embedding-4B` + `Qwen3-Reranker-0.6B` | 独显空闲显存 **3.5 – 6.2 GB** | 8 GB 独显（Windows 桌面常驻场景，双模型全 GPU 且不触发共享显存降速） |
| **`cpu`** | 同上（自动纯 CPU 回退） | 系统内存 **≥ 16 GB** | 无独显机器或低显存轻薄本 |
| **`remote`** | 跳过本地 `llama-server` | 无本地显存要求 | 在 `config/inference.local.yaml` 对接远端 OpenAI / vLLM / Ollama 兼容 API |

> **磁盘空间预估**：完整卡带 + 媒体图包解压后约 `2.4 GB`；`balanced` 档本地模型权重约 `2.9 GB`（`full` 档约 `5.0 GB`）；Python 依赖与浏览器内核约 `1.2 GB`。建议预留 **8–10 GB** 磁盘空间。

---

### 2. 快速开始（6 步开箱即用）

系统内置跨平台一键部署脚本 `scripts/bootstrap.py`（支持 Windows / macOS / Linux），按以下 6 步依次执行即可：

#### 步骤一：克隆代码仓库

```bash
git clone https://github.com/La-Rencontre/bee-sting-system.git
cd bee-sting-system
```

#### 步骤二：一键下载官方静态卡带与媒体包（`v1.1.0`）

从 GitHub Release 直链拉取核心卡带（`972.04 MiB`）与可选媒体包（`577.04 MiB`），自动核验 `SHA256SUMS.txt` 并解压至 `cartridges/official_canon/`（已存在且校验一致的文件会自动跳过）：

```bash
# 推荐：下载完整核心卡带 + 媒体图包（约 1.51 GiB）
uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --tag v1.1.0

# （可选）国内加速：附加 --gh-proxy 前缀
# uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --tag v1.1.0 --gh-proxy https://ghfast.top/

# （可选）硬盘空间紧张：追加 --core-only 仅下载核心卡带（972.04 MiB，不含图片）
# uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --tag v1.1.0 --core-only
```

#### 步骤三：一键下载本地推理边车模型权重

所有向量编码与重排均在本地完成，不消耗外部 LLM API Token。国内网络推荐始终附加 `--mirror`（自动切换 `hf-mirror.com`，支持断点续传）：

```bash
# 方案 A：8 GB 独显 / 显存紧张设备推荐（balanced 档：4B Embed + 0.6B Rerank）
uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --profile balanced --mirror

# 方案 B：12 GB+ 独显 / Apple Silicon 高配设备（full 档：双 4B 模型）
# uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --profile full --mirror
```

#### 步骤四：安装运行态依赖与浏览器内核

一键同步 Python 依赖并安装 Patchright Chromium 内核（供内置 `fetch_web_page` 抓取 NGA / IOP Wiki / PTT / 知乎长文；仅需离线编译新卡带的开发者才需追加 `--with-compiler`）：

```bash
uv run --no-project python scripts/bootstrap.py deps
```

*(可选但对 NVIDIA 独显强烈推荐)* 复制推理配置模板并在 `config/inference.local.yaml` 中指定 CUDA 版 `llama-server` 路径或自定义档位/远程 API：

```bash
# Windows PowerShell: Copy-Item config/inference.example.yaml config/inference.local.yaml
cp config/inference.example.yaml config/inference.local.yaml
```

#### 步骤五：启动本地边车并运行一键体检

```bash
# 1. 启动本地推理边车（默认 --profile auto，按空闲显存自动决定 full/balanced 与 GPU 层数）
uv run python scripts/local_inference/sidecar.py start

# 2. 运行一键健康检查（逐项校验卡带、模型、llama-server 后端、双边车连通性、浏览器内核与 AGENTS.md）
uv run python scripts/bootstrap.py doctor
```

体检全部为 `OK` 即表示本地底层服务完全就绪（不用时可运行 `uv run python scripts/local_inference/sidecar.py stop` 释放显存）。

#### 步骤六：接入 MCP 并将 AI 客户端的工作区指向本仓库目录（关键！）

> **初次部署最容易漏掉的一步**：本系统的完整考据能力由 **「MCP 检索工具」+「根目录 `AGENTS.md` 骨架与 `.agents/skills/` 专职考据技能」** 两部分共同组成。请务必同时完成以下两项配置：

1. **在 AI 客户端 / Harness 工具（Antigravity、Claude Desktop、Claude Code、Cursor、Windsurf、DSH 等）中注册 MCP 服务**（与 [`config/mcp_config.example.json`](config/mcp_config.example.json) 写法一致；将路径替换为你的实际克隆目录，Windows 请用正斜杠 `/`）：

   ```json
   {
     "mcpServers": {
       "gfl-lore-assistant": {
         "command": "uv",
         "args": [
           "run",
           "--directory",
           "C:/bee-sting-system",
           "--no-sync",
           "--package",
           "gfl-mcp",
           "gfl-mcp-server"
         ]
       }
     }
   }
   ```

   - `--no-sync --package gfl-mcp` 确保直接复用 `bootstrap.py deps` 装好的纯运行态虚拟环境，不会在 MCP 启动时触发 Workspace 重新同步或拉入 `gfl-compiler`。
   - 默认无需配置 `env`：服务端会自动定位仓库根目录、`config/spaces.yaml`（缺失回退 `config/spaces.example.yaml`）、`data/staging.db` 与 `config/inference.local.yaml`；如需自定义路径或接入远程推理 API，可按需在 `env` 中追加 `GFL_PROJECT_ROOT`、`GFL_SPACES_CONFIG`、`GFL_STAGING_DB`、`GFL_EMBED_API_BASE`、`GFL_RERANK_API_BASE`、`GFL_RERANK_PROTOCOL`。

2. **将 Harness / AI 客户端的工作区（Workspace / 打开项目文件夹）指向你克隆的 `bee-sting-system` 目录**：
   - 这样客户端会自动加载根目录的 `AGENTS.md`（全局考据宪法与编年史骨架）和 `.agents/skills/`（宏观剧情考据、人物活人感考据、数据策展技能）；
   - 如果使用仅支持纯 MCP 而无工作区概念的客户端（如 Claude Desktop），也可将 `AGENTS.md` 与 `docs/SKILL_*.md` 添加至 Project Instructions / System Prompt。
3. **快速验收**：在新对话里问一句 `查一下《斯洛伐克盐矿勘测报告》里芬布尔行动发生了什么，并给出原文锚点`，若 AI 自动调用 `search_lore` / `fetch_context` 并给出精确 `gfl2:tg_import:events_1124:...` 锚点，即部署大功告成！

---

### 3. 常用脚本参数调节速查（边车 / 后端 / 测试台）

#### ① 本地边车生命周期与档位调节（`scripts/local_inference/sidecar.py`）

```bash
# 默认自动探测硬件与空闲显存（推荐）
uv run python scripts/local_inference/sidecar.py start

# 手动锁定性能档位：full（双 4B） / balanced（4B + 0.6B） / cpu（纯 CPU）
uv run python scripts/local_inference/sidecar.py start --profile balanced
uv run python scripts/local_inference/sidecar.py start --profile full
uv run python scripts/local_inference/sidecar.py start --profile cpu

# 查看边车健康状态、端口、实际后端与 GPU 显存占用
uv run python scripts/local_inference/sidecar.py status

# 停止并释放全部 llama-server 后台进程与显存
uv run python scripts/local_inference/sidecar.py stop
```

#### ② 后端与显存细调（`config/inference.local.yaml`，不被 Git 追踪）

复制 `config/inference.example.yaml` 为 `config/inference.local.yaml` 后，可按需修改以下高频项（优先级：`GFL_* 环境变量 > CLI 参数 > config/inference.local.yaml > inference.yaml > inference.example.yaml`）：

| 配置路径 | 可选值 / 示例 | 作用说明 |
| --- | --- | --- |
| `runtime.backend` | `auto` / `cuda` / `metal` / `rocm` / `vulkan` / `cpu` / `remote` | 默认 `auto` 自动探测；若对接远端 API 设为 `remote` 即可跳过本地 `llama-server` |
| `runtime.profile` | `auto` / `full` / `balanced` / `cpu` | 固定默认档位，避免每次命令行手敲 `--profile` |
| `runtime.llama_server_path` | `"C:/bee-sting/bin/llama-cuda/llama-server.exe"` | 显式指向 CUDA / Metal / Vulkan 指定二进制（解决 Windows `winget` 默认拉到 Vulkan 版的问题） |
| `runtime.gpu_layers` | `auto` 或具体整数（如 `99` / `0`） | 手动控制卸载到 GPU 的层数（`0` 强制纯 CPU） |
| `embedder.base_url` / `api_key` | `"http://127.0.0.1:18081/v1"` 或远端 URL | 切换远程 OpenAI 兼容向量端点及鉴权密钥 |
| `reranker.base_url` / `concurrency` | `"http://127.0.0.1:18082"`、`concurrency: 2` | 切换重排端点、调整并发度与慢设备超时 `timeout_sec` |

#### ③ 本地 RAG 检索测试台（`scripts/eval/simple_rag_ab.py`）

无需消耗任何云端 LLM 额度，即可直接对比 **[A 组：纯词法无 AI 基线]** vs **[B 组：三支柱混合检索 + 本地重排]**：

```bash
# 进入交互式检索控制台（默认挂载已发布的 cartridges/official_canon/）
uv run python scripts/eval/simple_rag_ab.py

# 单次非交互查询（适合脚本验证）
uv run python scripts/eval/simple_rag_ab.py --query "芬布尔行动 亚霍德纳盐矿"

# 单次命令行直接跑 brief_lore 章节速览
uv run python scripts/eval/simple_rag_ab.py --query ":brief 直播重连世界海"

# 不开本地边车，仅测试纯词法检索（零显存占用）
uv run python scripts/eval/simple_rag_ab.py --no-sidecar --query "白雪莉 魏丝"

# 开发者模式：只读挂载未发布的编译工作态 data/ledger.db + data/derived/ 提前验收新数据
uv run python scripts/eval/simple_rag_ab.py --workspace
```

**常用启动参数**：`-k / --limit <数量>`（Top-K，默认 `5`）、`--tier <数字>`（`canon_max_tier`，默认 `50` 开放全层级含隔离废案与私有笔记，设 `30` 可仅限正史）、`--space <all|official_canon|private_notes>`、`--batch <问题文件.txt>`、`--export-on-single`；检索与 `:brief` 结果均默认按 `score` 降序展示（最高分置顶）。

**交互模式内快捷指令**：
- 直接输入中文问题：默认跑 A/B 对比（支持前缀 `detail:`、`macro:`、`rel:`、`xl:`、`vec:`、`graph:`、`lex:`）
- `:brief <问题>`：运行 `brief_lore` 宏观编年章节速览与跨作因果子图
- `:show <编号>`：展开 B 组第 N 条的完整切片、章节摘要与前 5 后 20 行原文
- `:sim <编号> [text|summary|blend]`：以该条为种子做跨文档向量跳跃
- `:tier <数字>` / `:k <数字>` / `:space <名称>`：动态切换层级、Top-K 与空间
- `:export [文件名]`：将 Top-K 展开上下文导出为单轮 Vanilla RAG Prompt（`data/derived/last_vanilla_prompt.md`）

---

### 4. 日常使用与常用提示词示例

接入 MCP 并确保工作区已加载 `AGENTS.md` 与 `.agents/skills/` 后，直接用自然语言提问即可：

| 使用场景 | 推荐提示词示例 | 系统自动行为 |
| --- | --- | --- |
| **宏观剧情与编年梳理** | `梳理 2074–2075 年莫科什动荡到《天命终轨·上篇》的完整因果链` | 先调 `brief_lore` 按年拉取章节概览，再结合 `search_lore` 与社区长文交叉求证 |
| **人物跨作深挖** | `结合三部作品，深度剖析莉丝贝特（Kar98k）的性格反差与和指挥官的关系演变` | `resolve_entities` 自动跨作等价展开，深挖原声潜台词与破防细节，拒写干瘪履历 |
| **机密情报与世界观核查** | `查一下《斯洛伐克盐矿勘测报告》(AH0001) 中芬布尔行动对当地造成了什么后果` | 三支柱检索命中 `Tier 15` 官方原件转录，附精确 `record_id` 锚点与溯源声明 |
| **武器 / 敌方图鉴与活动伏笔** | `《直播重连世界海》里陶里达集团、ECHO-7 和 C19 的关系，以及 6P33 武器设定` | 同步检索剧本与 `doc_type='codex'` 图鉴，经 `fetch_context` 核验完整前后文 |
| **立绘 / CG / 态势图核验** | `调出卡萝在少前1、云图、追放三个时期的头像/立绘对比` | `search_media` + `fetch_media_asset` 导出本地内容寻址图片预览 |
| **动态入库私人资料** | `请将[URL/文档]动态入库，利用你的原生多模态能力读图并进行简单描述。` | 写入 `data/staging.db` 暂存队列，等待你在终端运行 `uv run gfl-admin review` 审批 |

---

### 5. 核心功能亮点

| 核心能力 | 解决什么痛点 | 实现方式 |
| --- | --- | --- |
| **三支柱混合检索** | 单用向量容易断章取义，宏观脉络答不上来 | 融合 **Pillar 1（SQLite FTS5 目录/时间轴）**、**Pillar 2（LanceDB 语境增强三视角向量）** 与 **Pillar 3（HippoRAG 2 `igraph` PPR 多跳图谱）**，兼顾原句精查与百年因果。 |
| **自适应本地双边车** | 传统重排慢、多跳上下文冗余、8 GB 显存易爆 | 端口 `18081` 跑 `Qwen3-Embedding-4B`，`18082` 跑 `Qwen3-Reranker-4B / 0.6B`；支持 CUDA / Metal / ROCm / Vulkan / CPU / 远程 API，按空闲显存自动选档，载荷与路标分离大幅压缩上下文。 |
| **内外双核网页深读** | 本地底账不包含最新社区深度解析与外站 Wiki 汇总 | 内置 `mcp__gfl_lore__fetch_web_page` + `interact_web_page`（基于 Patchright 反检测、支持标尺图交互与 PTT/Wayback 镜像回退），与本地底账交替互喂。 |
| **人物“活人感”考据** | 传统 AI 写角色分析像念 HR 履历表、冰冷空洞 | 内置人物考据专职技能：拆解表里反差（铠甲 vs 软肋）、原声台词潜台词翻译与私人破防细节，辅以 28 组跨作等价自动展开。 |
| **四态矛盾临时处分** | 官方吃书、不可靠叙事与视角差导致逻辑崩塌 | 区分已确诊吃书、角色认知局限、未解留白/悬案、跨层级信源冲突，绝不强行脑补圆谎，末尾附紧凑《临时处分与疑点披露栏》。 |
| **`gfl-admin` 双控审签** | AI 随意写库会污染底账，纯手工录笔记又太繁琐 | 官方卡带物理 `?mode=ro` 只读挂载；AI 仅能经 `propose_mutation` 提交幂等提案至 `data/staging.db`，人类在终端通过 `uv run gfl-admin review` 核验 Diff 后原子落盘私有空间。 |

---

### 6. FAQ / 常见问题解答

#### Q1：运行本地边车需要什么配置？8 GB 笔记本能流畅跑吗？
- **8 GB 独显笔记本（推荐 `balanced` 档）**：`sidecar.py start` 默认 `--profile auto` 会在可用显存 `< 6.2 GB` 时自动切换至 `balanced` 档（`Qwen3-Embedding-4B` + `Qwen3-Reranker-0.6B`）。在 NVIDIA CUDA 下两者均可完整驻留 GPU（实测保留 2 GB+ 空余显存），单次 `search_lore` 仅需约 `1–2 秒`。
- **12 GB+ 独显 / Apple Silicon（`full` 档）**：直接以双 4B 满血模型全 GPU 运行。
- **无独显（CPU）或远程 API**：无 GPU 时自动回退 CPU（建议内存 ≥ 16 GB）；也可在 `config/inference.local.yaml` 中将 `runtime.backend` 设为 `remote` 对接外部兼容 API。

#### Q2：国内网络下载卡带或模型超时 / 限流怎么办？
- **下载模型**：务必加上 `--mirror`（`scripts/bootstrap.py models --mirror`），自动走 `hf-mirror.com` 并支持断点续传。
- **下载静态卡带**：`bootstrap.py data` 使用 GitHub Release 直链下载（零 `api.github.com` 匿名配额消耗，彻底告别 403 限流）；国内网络可额外附加 `--gh-proxy https://ghfast.top/` 等加速前缀，或直接在浏览器下载 Release 附件后执行：

  ```bash
  mkdir -p cartridges
  tar --zstd -xf official_canon_core.tar.zst -C cartridges
  tar --zstd -xf official_canon_media.tar.zst -C cartridges
  ```

#### Q3：提示 `llama-server` 找不到，或默认装成了 Vulkan 想换 CUDA？
- 复制 `config/inference.example.yaml` 为 **`config/inference.local.yaml`**，填入 `runtime.llama_server_path` 指向官方 CUDA 发行版中的 `llama-server.exe`（Windows 下 `winget install ggml.llamacpp` 默认是 Vulkan 版，NVIDIA 显卡换用官方 CUDA 12.x 版重排与向量吞吐可提速数倍）。
- 修改后运行 `uv run python scripts/bootstrap.py doctor`，会自动核验二进制后端与显卡是否匹配。

#### ~~Q4：如何让 AI 调阅隔离区废案或泄露档案（Tier 40）？~~（已默认全层级开放）
- **已默认全层级开放**：引擎与 `simple_rag_ab.py` 现默认 `canon_max_tier=50`（完整涵盖正史 10–25、隔离废案/53 张战役态势图 40 与私有笔记 50，不默认限制检索能力；如需严格纯正史可显式指定 `canon_max_tier=30`）；输出时仍会显式标注信源层级并分栏呈现，绝不与正史混为一谈。

#### Q5：如何添加我自己的私人考据笔记或外部资料？
支持**与 LLM 对话交互动态入库**与**本地目录入库**两种方式：
1. **对话动态入库（推荐）**：直接将网页 URL 或本地文档交给考据助手发起入库提案。
   - **提示词实例**：
     > `请将[URL/文档]动态入库，利用你的原生多模态能力读图并进行简单描述。`
2. **本地笔记目录**：将 Markdown / TXT 文档放入 `data/private_notes/`。
3. **终端双控审批**：

   ```bash
   uv run gfl-admin list     # 查看当前 staging.db 绝对路径与待审提案列表
   uv run gfl-admin review   # 交互式审阅 Diff 并一键批准落库至 private_notes (Tier 50)
   ```

#### Q6：网页抓取使用的是什么工具？能否改用本机第三方 fetch 工具？
- 本工具**默认禁用宿主原生 fetch 工具**（例如无反检测与本地凭证的 `web_fetch`），统一使用内置的 `mcp__gfl_lore__fetch_web_page`（配合 `interact_web_page`）抓取 NGA、IOP Wiki、PTT、知乎等站点的反爬长文。
- 若你希望改用本机安装的第三方 fetch 工具，请在给 AI 的提示词中**显式指定**。

#### Q7：如何快速验证本地检索链路是否正常？为什么开发者更新工作态后默认脚本查不到？
- 启动边车后，直接运行内置 RAG 对照测试脚本：

  ```bash
  uv run python scripts/eval/simple_rag_ab.py
  ```

- 若你在开发者模式下刚编译了工作态 `data/` 但尚未执行 Stage 4 发布至 `cartridges/official_canon/`，脚本启动时会自动提示工作态领先，此时追加 `--workspace` 即可直查工作态新数据。

---

## 第二部分：面向开发者（架构设计与编译管线）

### 1. 架构总览与纵向四层控制链

蜂针系统采用**纵向四层物理隔离控制链**，实现“治理下放、读写隔离、工作态单向发布至只读卡带”：

```text
+----------------------------------------------------------------------------------+
|                             人类治理层 (Human Governance)                        |
|        AGENTS.md / SKILL.md / 三轴审签 (static_ingest) / 双控终审 (gfl-admin)     |
+----------------------------------------------------------------------------------+
                                         | 战略宪法 & 审签落盘
                                         v
+----------------------------------------------------------------------------------+
|                          LLM 决策调度层 (Orchestration & Decision)               |
|             主代理 (意图/编排/四态处分) <===> 专职检索子代理 (证据卡回传)          |
+----------------------------------------------------------------------------------+
                                         | 混合查询 / <=200 tok Bonus 路标回传
                                         v
+----------------------------------------------------------------------------------+
|                           RAG 检索与索引层 (Retrieval & Indexing)                |
|  Pillar 1: 目录编年(FTS5) | Pillar 2: 三视角向量(LanceDB) | Pillar 3: 图谱(igraph)|
|           Web 实时深读 (Patchright) | 本地/远程 Embedding & Reranker 边车        |
+----------------------------------------------------------------------------------+
                                         | 只读挂载 (?mode=ro) / 隔离空间查询
                                         v
+----------------------------------------------------------------------------------+
|                         数据库持久化底账层 (Immutable Canon Ledger)              |
| Official(10) | Primary Transcribed(15) | Artbook(20) | Leak(40) | Private(50)    |
+----------------------------------------------------------------------------------+
```

---

### 2. 横向五类数据资产与信源分级

| 信源等级 | 空间 / 标识 | 数据范畴 | RAG 默认可见性与隔离规则 |
| --- | --- | --- | --- |
| **Tier 10** | `official_canon` | 《少前1》《少前2》《云图计划》《逆向坍塌》游戏内主线、活动、人形档案、语音、武器与敌方图鉴 | **默认核心层**：最高权威，静态卡带只读不可变。 |
| **Tier 15** | `official_canon` (`tg_import`) | 社区转录的纯净官方机密情报与世界观原件（53 篇，如 AH0001 / RE032 / STR-03A482） | **默认核心层**：介于原生解包（10）与设定集 OCR（20）之间，`meta_json` 完整标注转录溯源。 |
| **Tier 20** | `artbook` / 科学家参考卡 | 官方出版《艺术设定集 1 / 2 / 3》OCR 精校本及 4 张科学家人物参考卡（附核对备注） | **默认核心层**：官方出版与参考口径。 |
| **Tier 25** | `bakery_legacy` | 2013 原版《面包房少女》剧本与历史机密文档 | **默认核心层**：早期设定演进对照。 |
| **Tier 30** | `canon_max_tier=30` | 可选纯正史过滤阈值 | **可选过滤线**：默认 `canon_max_tier=50` 开放全层级；需要严格纯正史查询时可显式收紧至 `30`。 |
| **Tier 40** | `leak` | 内部解包废案、早期草稿、53 张战役态势图 | **默认可见（显式打标）**：引擎默认可见，答复须显式标注信源层级并与正史分栏呈现。 |
| **Tier 50** | `private_notes` | 社区考据长文、用户私有笔记与外部转正资料 | **隔离层**：独立私有空间，永不污染官方底账。 |
| **悬案簿** | `open_cases` | 跨作逻辑裂隙、待解伏笔与待核实吃书挂牌 | **旁挂表**：仅记录跟踪，不篡改正史状态。 |

---

### 3. 核心机制深度拆解

#### ① 三支柱混合检索（Three-Pillar Retrieval）
- **Pillar 1 · 三维目录与词法索引（SQLite FTS5）**：基于自定义 `jieba` 词典、疑问词清洗、28 组跨作等价展开表（`config/entity_equivalences.yaml`）与 `时间轴 (1905–2112) × 实体轴 × 书册章节树` 构建；`brief_lore` 一阶按年汇总章节摘要与因果子图并内置强命中低分噪声裁切，`browse_catalog` 支持三轴浏览。
- **Pillar 2 · 语境增强三视角密集向量（LanceDB `float16[1024]`）**：采用 Contextual Retrieval 范式，为每片台词生成 `context_prefix` 与 `summary_cn`，在 LanceDB 中同时维护 `text_vec`、`summary_vec`、`meta_vec`（`39,606` 行）与 `tree_nodes`（`12,563` 行章节级向量），按统一 `h2` 哈希契约纯增量更新。
- **Pillar 3 · 跨章多跳知识图谱（HippoRAG 2 / `igraph` PPR）**：离线抽取标准化 OpenIE 三元组（当前 `71,176` 节点、`471,481` 边、`108,228` 三元组），查询期运行 Personalized PageRank 拉通跨作隐蔽关联。

#### ② 跨平台统一推理边车（`inference_config.py` + `sidecar.py`）
- 统一配置优先级：`GFL_* 环境变量 > 显式参数 > config/inference.local.yaml > config/inference.yaml > config/inference.example.yaml`。
- 自动探测 CUDA / Metal / ROCm / Vulkan / CPU 与实测空闲显存，自动选择 `full`（双 4B）或 `balanced`（4B Embed + 0.6B Rerank），并支持单次端点锁定、持久连接池、显式实体锚定护栏与池化批量重排。

#### ③ 四态矛盾处置与 OOP 运行时标签反射
- 矛盾按“已确诊吃书 / 角色认知局限 / 未解留白悬案 / 跨层级信源冲突”四态处置；
- 一切业务标签语义、允许值与披露约束均通过 `bonus_signals.tag_definitions`（硬限 `≤ 200 Token`）与 `inspect_tag_registry` 在运行时反射获取，零硬编码。

#### ④ 双控隔离写通道（Dual-Control Write Gate）
- `server.py` 与 `admin_cli.py` 共用统一路径解析器（`GFL_STAGING_DB` / `GFL_PROJECT_ROOT` / 源码仓根自动定位），杜绝路径错位；
- AI 仅能调用 `preview_ingest_mutation` 预检并经 `propose_mutation` 写入 `data/staging.db`，所有变更须由人类在 `gfl-admin review` 审签落盘。

---

### 4. 项目目录结构

```text
bee-sting-system/
├── .agents/                         # 智能体技能（plot/character/curator）、Hooks 与 MCP 配置
├── cartridges/                      # 只读静态卡带区（不入 Git，由 Release 下载解压）
│   ├── official_canon/              # 官方卡带（ledger.db, index_p1.db, vectors.lance, hipporag/, media/）
│   └── README.md
├── config/                          # 词表、等价组、标签注册表与配置模板
│   ├── entity_equivalences.yaml     # 28 组跨作角色等价展开
│   ├── gfl_glossary.yaml            # 专有术语词表
│   ├── tag_registry.yaml            # OOP 运行时标签规则注册表
│   ├── inference.example.yaml       # 本地/远程推理边车配置模板
│   ├── spaces.example.yaml          # 多空间挂载配置模板
│   └── sources.example.yaml         # 外部抓取代理与站点模板
├── data/                            # 可变运行态与工作态编译区（不入 Git）
│   ├── private_notes/               # 私有考据空间 (Tier 50)
│   └── staging.db                   # 双控写通道暂存库
├── docs/                            # 同步发布的 Skill / Agent 规范与跨平台部署文档
├── models/                          # 本地 GGUF 模型权重存放目录（不入 Git）
├── packages/
│   ├── compiler/                    # 离线 ETL、三轴增量扫描、M3 增强、图鉴/媒体提取与双包打包器
│   ├── engine/                      # 三支柱检索引擎、统一推理配置、重排与多空间注册表
│   └── mcp_server/                  # FastMCP 服务端、gfl-admin 审签 CLI、反爬网页深读器
├── scripts/
│   ├── bootstrap.py                 # 跨平台一键部署脚本 (data / models / deps / doctor)
│   ├── build_agents_skeleton.py     # AGENTS.md 静态骨架蒸馏与零漂移校验
│   ├── etl/                         # 增量入库、M3 编排、媒体补录与一键发版 CLI
│   ├── eval/                        # 向量对齐与 RAG 测试脚本 (simple_rag_ab.py 等)
│   └── local_inference/             # 跨平台边车生命周期管理器 (sidecar.py)
├── AGENTS.md                        # 静态全局考据骨架（受 Token 预算与零漂移门禁校验）
├── pyproject.toml                   # uv workspace 配置
├── README.md                        # 中文说明（默认）
└── README.en.md                     # English README
```

---

### 5. 增量静态入库与发版管线（`v1.1.0`）

如需基于新版艾莫号图书馆数据或自定义语料制作新版静态卡带（需先安装编译器依赖 `uv run --no-project python scripts/bootstrap.py deps --with-compiler`），全流程严格遵循**工作态 `data/` 增量编译 → 单向发布至 `cartridges/official_canon/` → 门禁双包发版**，零存量向量重算：

```text
[ElmoLibrary / inbox] ──► static_ingest.py scan + export-brief（差量扫描 + 三轴缺口简报）
                                │
                                ▼
                  三轴提案 JSON + validate-and-stage --approve（原子备份 + 写入工作态 data/）
                                │
                                ▼
                  run_m3_overnight.py（统一 JsonLlmRunner: Vertex / OpenAI-Compat / Offline Batch）
                   ├─ Stage 1: 语境精炼与章节摘要 ──► data/enrichments/enrichments.db
                   └─ Stage 2: OpenIE 抽取 + 本地 igraph ──► data/derived/hipporag/
                                │
                                ▼
                  export-colab-job ──► Colab GPU 4B Delta 编码 ──► import-colab-job（h2 哈希纯增量合并）
                                │
                                ▼
                  ingest_elmo_media.py ──► Stage 4 单向发布 ──► release_cartridge.py（门禁 + 双 .tar.zst）
```

核心命令流水线示例：

```bash
# 1) 差量扫描并导出三轴缺口简报（可选 --exclude-doc-ids 排除冗余项）
uv run python scripts/etl/static_ingest.py scan \
  --elmo-dir <ELMO_SITE_DATA_DIR> \
  --ledger data/ledger.db \
  --out-dir data/runs/my_release \
  --source-name my_release
uv run python scripts/etl/static_ingest.py export-brief --run-dir data/runs/my_release

# 2) 三轴提案干跑校验（0 报错后再加 --approve 落盘至工作态 data/）
uv run python scripts/etl/static_ingest.py validate-and-stage \
  --run-dir data/runs/my_release \
  --proposal data/runs/my_release/three_axis_proposal.json \
  --workspace-dir data

# 3) M3 Stage 1/2 增量增强与工作态 HippoRAG 建图（支持 --dry-run 预估与 --max-budget-usd 预算硬顶）
uv run python scripts/etl/run_m3_overnight.py \
  --llm-backend openai --base-url https://api.deepseek.com --model deepseek-flash \
  --max-concurrency 20 --timeout-sec 300 --max-budget-usd 5.0 \
  --skip-phase0 --skip-stage3 --skip-stage4

# 4) 导出 Colab Delta 向量包 → 云端 GPU 编码 → 安全校验回灌（先校验 SHA-256/维度/L2 范数再合并）
uv run python scripts/etl/static_ingest.py export-colab-job \
  --baseline-cartridge data/derived \
  --delta-manifest data/runs/my_release/delta_manifest.json \
  --out-dir data/colab_jobs/my_delta
# （在 Colab GPU 跑完 run_embed_remote.py 并将结果拉回 data/colab_jobs/my_delta_out 后：）
uv run python scripts/etl/static_ingest.py import-colab-job \
  --job-output data/colab_jobs/my_delta_out \
  --workspace-vectors data/derived/vectors.lance \
  --workspace-hipporag data/derived/hipporag \
  --baseline-cartridge data/derived \
  --tombstones data/colab_jobs/my_delta/tombstones.json

# 5) 增量媒体补录 → Stage 4 单向发布（发布前请先断开占用 official_canon 的 MCP 进程）→ 一键全门禁与双 .tar.zst 打包
uv run python scripts/etl/ingest_elmo_media.py ingest --elmo-root <ELMO_ROOT> --cartridge-dir data --index-p1 data/derived/index_p1.db
uv run python -m gfl_compiler.m3.stage4_cartridge
uv run python scripts/etl/release_cartridge.py \
  --cartridge-dir cartridges/official_canon \
  --out-dir release_out \
  --release-tag v1.1.0 \
  --update-skeleton --check-skeleton \
  --embed-url http://127.0.0.1:18081/v1
```

---

## 第三部分：致谢清单

本项目的诞生与数据完整性离不开以下团队、平台及社区研究者的无私奉献，特此致以最崇高的敬意：

1. **艾莫号图书馆 ([elmolibrary.com](https://elmolibrary.com/#))** —— 感谢艾莫号图书馆长期以来对《少女前线》《云图计划》《少前2：追放》《逆向坍塌：面包房行动》海量剧本文献、语音与图鉴的完整收录与开放维护。
2. **《少女前线世界观补全计划》([time.graphics/line/686540](https://time.graphics/line/686540))** —— 感谢格里芬匿名版及世界观补全计划编纂组梳理的 1905–2112 宏大编年史与战役时间轴。
3. **少女前线玩家社区与考据同行** —— 感谢 NGA 16LAB 研究院、IOP Wiki、贴吧考据组、PTT 少女前线板及 B 站剧情考据创作者们多年沉淀的深度考据与人物解析。

---

## 第四部分：版权与同人免责声明

### 1. 软件许可证
本项目软件代码、索引算法、MCP 服务端及工具链采用 **[MIT License](LICENSE)** 开源。

### 2. 著作权与免责声明
- **知识产权归属**：《少女前线》《少女前线2：追放》《云图计划》《逆向坍塌：面包房行动》等作品中的世界观设定、角色名称、剧情台词、插画美术及关联文本文献之著作权与商标权，**完整归属于上海散爆网络科技有限公司（Sunborn Network / MICA Team）及其关联权利方**。
- **非商用同人性质**：本项目为**纯粹的 ACG 同人研究、世界观考据与开源技术探索项目**，不具有任何商业盈利性质，不提供任何商业化服务。
- **免责条款**：底账中收录的文本内容仅供同人剧情考据与学术研判参考，不代表官方最终解释权。如权利方认为本项目特定内容涉及侵权，请联系维护者及时处理。
