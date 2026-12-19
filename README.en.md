# bee-sting-system

**Language / 语言**: [简体中文](README.md) | **English**

### Girls' Frontline Franchise AI Lore & Story Research Assistant | 少女前线系列 AI 剧情考据助手

> **"Bee Sting" (*Bienenstich*)** — Originally the codename of the former East German Stasi intelligence network in *Girls' Frontline*.
>
> Named after it, this project is an **Agentic RAG & AI Lore Research Assistant** built specifically for the entire *Girls' Frontline* universe (*Girls' Frontline*, *Girls' Frontline 2: Exilium*, *Neural Cloud*, and *Reverse Collapse: Code Name Bakery*).

Designed for the pain points of researching massive fictional narratives (12M+ Chinese characters of story text, 200+ characters, a 1905–2112 chronology, multi-version retcons, and conflicting sources), the system is built on the **Model Context Protocol (MCP)** with a **four-layer vertical control chain** and a **three-pillar hybrid retrieval architecture**, solving the common LLM issues of macro-blindness, micro-hallucination, pronoun drift, flat characterization, and missing cross-title context.

## Table of Contents

- [Part 1: For Users (Installation & Usage)](#part-1-for-users-installation--usage)
  - [1. Quick Start (5 Steps Out of the Box)](#1-quick-start-5-steps-out-of-the-box)
  - [2. Core Highlights](#2-core-highlights)
  - [3. FAQ](#3-faq)
- [Part 2: For Developers (Architecture & Core Mechanisms)](#part-2-for-developers-architecture--core-mechanisms)
  - [1. Architecture Overview & Four-Layer Control Chain](#1-architecture-overview--four-layer-control-chain)
  - [2. Five Asset Tiers & Canon Hierarchy](#2-five-asset-tiers--canon-hierarchy)
  - [3. Deep Dive into Core Mechanisms](#3-deep-dive-into-core-mechanisms)
  - [4. Repository Structure](#4-repository-structure)
  - [5. Data Compilation & Ingestion Pipeline](#5-data-compilation--ingestion-pipeline)
- [Part 3: Acknowledgements](#part-3-acknowledgements)
- [Part 4: License & Non-Commercial Fan Disclaimer](#part-4-license--non-commercial-fan-disclaimer)

---

## Part 1: For Users (Installation & Usage)

### 1. Quick Start (5 Steps Out of the Box)

The system includes a cross-platform bootstrap script (`scripts/bootstrap.py`) supporting Windows, macOS, and Linux—no manual database or environment setup required.

#### Step 1: Clone the Repository

Open your terminal or PowerShell, clone this repository, and enter the project root:

```bash
git clone https://github.com/La-Rencontre/bee-sting-system.git
cd bee-sting-system
```

#### Step 2: Download Official Canon Cartridges & Media Pack

Run the data bootstrap command to download the official story cartridge (~612 MB) and optional content-addressed media pack (~575 MB) from GitHub Releases, verify SHA-256 checksums, and extract them into `cartridges/official_canon/`:

```bash
# Download both core canon cartridge and media pack
uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system

# (Optional) If disk space is limited, pass --core-only to download text canon only (~612 MB, no images)
# uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --core-only
```

#### Step 3: Download Local Sidecar Model Weights

The system runs local models for low-latency dense embedding and semantic reranking without burning external API tokens. Users in mainland China can pass `--mirror` to use `hf-mirror.com`. For GPUs with < 6.2 GB free VRAM, pass `--profile balanced` (4B Embedder + 0.6B Reranker) to avoid shared memory spillover:

```bash
# Default full profile (dual 4B models, requires >= 6.2 GB free VRAM)
uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --mirror

# Low-VRAM balanced profile (4B Embedding + 0.6B Reranker)
# uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --profile balanced --mirror
```

#### Step 4: Install Dependencies & Browser Runtime

Sync runtime Python dependencies and install the Patchright Chromium browser runtime (add `--with-compiler` only if you need offline cartridge compilation tools):

```bash
uv run --no-project python scripts/bootstrap.py deps
```

#### Step 5: Start Sidecars, Run Diagnostics & Connect MCP

1. **Start local 4B inference sidecars** (automatically launches background `llama-server` instances on Windows/macOS/Linux):

   ```bash
   uv run python scripts/local_inference/sidecar.py start
   ```

2. **Run health diagnostics** (verifies cartridges, models, sidecar endpoints, and browser runtime):

   ```bash
   uv run python scripts/bootstrap.py doctor
   ```

3. **Connect an MCP client**: This project exposes a standard Model Context Protocol (MCP) server (`gfl-mcp-server`) compatible with Cursor, Claude Desktop, DSH, Windsurf, etc.

   *Example for **Claude Desktop** (`config.json`):*

   ```json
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

### 2. Core Highlights

| Core Capability | Pain Point Solved | How It Works |
| --- | --- | --- |
| **Three-Pillar Hybrid Retrieval** | Fragmented snippets cause out-of-context quotes and macro blindness | Combines **Pillar 1 (Chronology & Catalog FTS5)**, **Pillar 2 (Contextualized Dense Vectors via LanceDB)**, and **Pillar 3 (Cross-Chapter HippoRAG Graph)** for both exact quotes and 1905–2112 macro arcs. |
| **Local Dual 4B Sidecars** | Slow reranking and bloated multi-hop context | Sidecar `18081` handles embedding and `18082` handles reranking, separating payload from signposts and cutting context overhead by ~70%. |
| **Live Web Deep Reading** | Local cartridges lack latest community analyses and wiki syntheses | Uses `mcp__gfl_lore__fetch_web_page` with anti-detection browser support to read NGA, IOP Wiki, PTT, etc., with interactive challenge solving and mirror fallback. |
| **Lived-In Character Profiling** | AI character summaries read like dry HR resumes | Enforces anti-resume rules: contrasts outer armor vs. inner vulnerability, translates subtext behind original dialogue, and highlights private, humanizing moments. |
| **4-State Contradiction Model** | Retcons and unreliable narrators break naive reasoning | Classifies conflicts into Confirmed Retcon, Character Perspective Bias, Open Narrative Gap, and Tier Conflict—surfaced transparently in an end-of-report disclosure block. |
| **Dual-Control `gfl-admin`** | Unchecked writes corrupt canon; manual ingestion is tedious | AI submits `propose_mutation` drafts to `staging.db`; human reviewers inspect diffs and atomically approve via `uv run gfl-admin review`. |

### 3. FAQ

#### Q1: What hardware is required for the local dual 4B models?
- **GPU (Recommended)**: Any NVIDIA GPU with $\ge 4\text{ GB}$ VRAM (the two quantized GGUF models use ~2.8 GB VRAM combined and run with very low latency).
- **CPU Fallback**: Without a dedicated GPU, `llama-server` falls back to CPU inference; $\ge 16\text{ GB}$ system RAM is recommended.

#### Q2: What if downloads time out or fail on restricted networks?
- When downloading models, **add `--mirror`** (`uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --mirror`) to use `hf-mirror.com`.
- For static cartridges, `bootstrap.py data` supports `--gh-proxy <prefix>` and resuming interrupted downloads, or you can manually download the `.tar.zst` assets from GitHub Releases and extract them into `cartridges/`.

#### Q3: What if `llama-server` is not found, or I want to use CUDA / a remote API?
- `llama-server` comes from `llama.cpp`. You can copy `config/inference.example.yaml` to **`config/inference.local.yaml`** to override the binary path, backend, profile, timeouts, concurrency, or remote OpenAI-compatible API endpoints.
- **Windows**: `winget install ggml.llamacpp` installs the Vulkan build by default; **for NVIDIA GPUs, download the official CUDA 12.x build from [llama.cpp Releases](https://github.com/ggml-org/llama.cpp/releases)** (use CUDA 12.8+ for RTX 50 / Blackwell) and set `runtime.llama_server_path` in `config/inference.local.yaml` (`bootstrap.py doctor` checks for mismatches).
- **macOS**: Run `brew install llama.cpp` (Apple Silicon uses Metal automatically).
- **Linux**: Install via your package manager or download the CUDA/ROCm/Vulkan release binary. To use a remote compatible API, set `runtime.backend: remote` and configure `base_url` / `api_key` in `config/inference.local.yaml`.

#### ~~Q4: How do I let the AI read quarantined leaks or datamined drafts (Tier 40)?~~ (Auto-Access Supported)
- ~~By default, retrieval is capped at `canon_max_tier=30` (official canon and published artbooks) to prevent source contamination.~~
- **Auto-Access Supported**: When researching unreleased drafts, datamined leaks, or the 53 campaign tactical maps, the AI autonomously raises `canon_max_tier=40` for that query without interrupting you for permission, and explicitly labels outputs as *Quarantined Leak / Non-Canon Draft*. You can also ask directly in chat to compare against quarantined leaks.

#### Q5: How do I add my own private research notes or external sources?
The system supports both **interactive LLM-driven dynamic ingestion** and **local batch scanning**:

1. **Interactive Dynamic Ingestion via LLM (Recommended)**: Hand a webpage URL or local document directly to the assistant to stage a mutation proposal, then approve it in your terminal.

   **Prompt Example**:
   > `请将[URL/文档]动态入库，利用你的原生多模态能力读图并进行简单描述。`
   > *(English equivalent: "Please dynamically ingest [URL/document] into the staging queue, using your native multimodal capability to read any images and add concise descriptions.")*

2. **Local File Batch Ingestion**: Place your Markdown or TXT notes into `data/private_notes/`.
3. **Review and Commit via CLI**:

   ```bash
   uv run gfl-admin review
   ```

   The tool scans staged proposals and new notes, builds vector indices and entity aliases, and safely merges approved items into `private_notes` (Tier 50) for immediate retrieval.

#### Q6: Which web fetch tool is used? Can I switch to a local third-party fetch tool?
- By default, this system **disables the host's native fetch tool** (such as unauthenticated `web_fetch`, which lacks browser anti-detection and local cookies) and routes all web reading through the built-in `mcp__gfl_lore__fetch_web_page` tool (paired with `interact_web_page`) to bypass anti-bot protections on NGA, IOP Wiki, PTT, Zhihu, etc.
- If you want to use a third-party fetch tool installed on your machine, **explicitly specify it in your prompt**.

#### Q7: How can I run a quick local RAG query test?
- You can use the built-in `scripts/eval/simple_rag_ab.py` script for quick RAG query testing:

  ```bash
  uv run python scripts/eval/simple_rag_ab.py
  ```

---

## Part 2: For Developers (Architecture & Core Mechanisms)

### 1. Architecture Overview & Four-Layer Control Chain

Instead of dumping every tool into an unstructured loop, the system enforces a **vertical four-layer control chain** with strict read/write isolation and unidirectional data projection:

```text
+----------------------------------------------------------------------------------+
|                             Human Governance Layer                               |
|                AGENTS.md / SKILL.md / Dual-Control Review (gfl-admin)            |
+----------------------------------------------------------------------------------+
                                         | Strategic Constitution & Approval
                                         v
+----------------------------------------------------------------------------------+
|                        LLM Orchestration & Decision Layer                        |
|        Lead Researcher (Intent/Synthesis) <===> Subagents (Evidence Cards)       |
+----------------------------------------------------------------------------------+
                                         | Hybrid Queries / Bonus Signposts
                                         v
+----------------------------------------------------------------------------------+
|                        RAG Retrieval & Indexing Layer                            |
|  Pillar 1: Catalog (FTS5) | Pillar 2: Dense Vectors (LanceDB) | Pillar 3: Graph  |
|                Live Web Reader (Patchright) | 4B Local Reranker                  |
+----------------------------------------------------------------------------------+
                                         | Read-Only Mount / Isolated Tiers
                                         v
+----------------------------------------------------------------------------------+
|                       Immutable Canon Ledger Layer                               |
|   Official Canon (Tier 10) | Artbook (Tier 20) | Leak (Tier 40) | Private (50)   |
+----------------------------------------------------------------------------------+
```

### 2. Five Asset Tiers & Canon Hierarchy

All records carry an explicit `canon_tier` integer to prevent cross-tier source contamination:

| Tier | Space / Key | Scope | Default Visibility & Policy |
| --- | --- | --- | --- |
| **Tier 10** | `official_canon` | In-game main story, major events, Doll profiles, and classified files across *GFL1 / GFL2 / NC / RC* | **Default Core**: Highest canonical authority; immutable. |
| **Tier 20** | `artbook` | Official *Artbooks 1 / 2 / 3* and OCR-verified confidential documents | **Default Core**: Official published reference. |
| **Tier 25** | `bakery_legacy` | 2013 original *Codename: Bakery Girl* scripts and legacy archives | **Default Core**: Historical evolution reference. |
| **Tier 30** | `canon_max_tier` | Default retrieval ceiling | **Safety Threshold**: Shields default queries from unreleased/unverified noise. |
| **Tier 40** | `leak` | Datamined/unimplemented drafts, early scripts, and 53 tactical campaign maps | **Quarantined**: LLM raises `canon_max_tier=40` on demand and labels outputs explicitly. |
| **Tier 50** | `private_notes` | Community long-form analyses, personal research notes, and promoted dynamic lore | **Isolated Space**: Never mutates `official_canon`. |
| **Open Cases** | `unresolved_cases` | Cross-title logic gaps, suspected retcons, and unclosed plot threads | **Sidecar Ledger**: Tracks open mysteries without altering canon. |

### 3. Deep Dive into Core Mechanisms

#### ① Three-Pillar Retrieval
- **Pillar 1 · Catalog & Chronology Index**: SQLite FTS5 with custom jieba dictionary and entity equivalence normalization across a 3D index (`1905–2112` timeline, entity axis, book/chapter tree), enabling macro sweeps via `brief_lore`.
- **Pillar 2 · Contextualized Dense Vector Retrieval**: Chunks are prefixed with `[Work/Chapter][Time Anchor][Characters Present][Context]` metadata headers to resolve pronoun ambiguity before LanceDB vector search.
- **Pillar 3 · Cross-Chapter Associative Graph (HippoRAG 2)**: Offline triple extraction + Personalized PageRank (`igraph`) surfaces multi-hop connections across major events and titles.

#### ② Dual 4B Local Sidecars (GGUF)
- **Port `18081` (Embedder)**: Runs local 4B embedding via `llama-server` for fast dense query encoding.
- **Port `18082` (Reranker)**: Runs local 4B cross-encoder reranking (`CrossSpaceReranker`) over candidates before returning compact evidence cards (`Payload & Signpost` separation).

#### ③ Four-State Contradiction Model
1. **Confirmed Retcon**: Marked via `superseded_by` with side-by-side old/new anchors.
2. **Character Perspective Bias (Unreliable Narrator)**: Isolated in reasoning without mutating the ledger.
3. **Open Narrative Gap / Unresolved Case**: Logged in `unresolved_cases` without hallucinating conclusions.
4. **Cross-Tier Source Conflict**: Ranked strictly by runtime `canon_tier` and disclosed in the report's *Provisional Rulings & Open Doubts* section.

#### ④ Dual-Control Write Gate
`official_canon` is mounted read-only (`?mode=ro`). AI tools can only submit idempotent proposals via `propose_mutation` into `data/staging.db`, which must be reviewed and approved by a human operator via `uv run gfl-admin review` before landing in `private_notes` or `staging`.

### 4. Repository Structure

```text
bee-sting-system/
├── .agents/                       # Agent rules, skills, hooks, and MCP config
│   ├── skills/                    # Specialized lore skills (plot/character/curator)
│   └── rules/                     # Governance rules & tool routing
├── cartridges/                    # Read-only canon cartridges
│   ├── official_canon/            # Official ledger, LanceDB vectors, HippoRAG graph, media
│   └── README.md                  # Extraction and mounting guide
├── config/                        # Config templates & entity/tag registries
│   ├── spaces.example.yaml        # Multi-space mounting config template
│   ├── sources.example.yaml       # Web fetcher cookie/proxy template
│   ├── inference.example.yaml     # Dual 4B sidecar config template
│   └── entity_equivalences.yaml   # Cross-title entity alias dictionary
├── data/                          # Runtime mutable data
│   ├── private_notes/             # Private research notes & promoted lore
│   └── staging.db                 # Dual-control staging database
├── docs/                          # Synchronized skill/agent docs & deployment guide
├── models/                        # Local 4B GGUF model directory
├── packages/                      # Workspace packages
│   ├── compiler/                  # ETL & M3 indexing pipeline
│   ├── engine/                    # Three-pillar engine, reranker, and space registry
│   └── mcp_server/                # FastMCP server, gfl-admin CLI, and web fetcher
├── scripts/                       # Bootstrap, skeleton builder, eval, and sidecar scripts
│   ├── bootstrap.py               # One-click setup (data/models/deps/doctor)
│   ├── build_agents_skeleton.py   # AGENTS.md builder & drift checker
│   ├── eval/                      # RAG evaluation & quick test scripts (simple_rag_ab.py)
│   └── local_inference/           # Dual 4B sidecar launcher (sidecar.py)
├── pyproject.toml                 # uv workspace configuration
├── README.md                      # Default Chinese README
└── README.en.md                   # English README (this document)
```

### 5. Data Compilation & Ingestion Pipeline

For rebuilding cartridges or ingesting custom unpacked scripts, the offline ETL pipeline lives in `packages/compiler`:

```text
[Raw Script TXT/JSON] ---> compiler.extractors (cleaning, chunking, context prefixing)
                             |
                             v
                     compiler.m3 (Phase 0-4 incremental pipeline)
                             |
   +-------------------------+-------------------------+
   |                         |                         |
   v                         v                         v
[ledger.db]            [vectors.lance]          [hipporag/]
SQLite FTS5 & Timeline   LanceDB 4B Vectors     igraph Knowledge Graph
```

```bash
# Incremental parsing
uv run python -m gfl_compiler.ingest.incremental_m3 --source-dir raw_data/new_event/

# Rebuild vector and cartridge outputs
uv run python -m gfl_compiler.m3.stage3_embed --db-path data/staging.db
uv run python -m gfl_compiler.m3.stage4_cartridge --output-dir cartridges/official_canon/
```

---

## Part 3: Acknowledgements

1. **Elmo Library ([elmolibrary.com](https://elmolibrary.com/#))** — For long-term preservation, categorization, and open access to story scripts, chapter trees, and character archives across all four *Girls' Frontline* titles.
2. **Girls' Frontline Worldview Completion Project ([time.graphics/line/686540](https://time.graphics/line/686540))** — For the 1905–2112 chronology and campaign timeline underpinning Pillar 1's temporal index.
3. **The *Girls' Frontline* Community & Lore Researchers** — Including NGA 16LAB, IOP Wiki, Baidu Tieba lore groups, PTT GirlsFront board, and Bilibili lore creators whose deep character and plot analyses inspired the system's narrative depth.

---

## Part 4: License & Non-Commercial Fan Disclaimer

### 1. Software License
The codebase, indexing algorithms, MCP server, and tooling in this repository are open-sourced under the **[MIT License](LICENSE)**.

### 2. Copyright & Disclaimer
- **Intellectual Property**: All worldbuilding, character names, story scripts, dialogue, artwork, and related materials from *Girls' Frontline*, *Girls' Frontline 2: Exilium*, *Neural Cloud*, and *Reverse Collapse: Code Name Bakery* are the sole copyright and trademark of **Shanghai Sunborn Network Technology Co., Ltd. (Sunborn Network / MICA Team)** and its respective rights holders.
- **Non-Commercial Fan Project**: This project is strictly a non-commercial fan research and open-source technical exploration tool, with no commercial services or monetization.
- **Disclaimer**: Texts indexed in the ledger are for fan lore research and analytical reference only and do not represent official canon rulings. If any rights holder believes specific content infringes their rights, please contact the maintainers for prompt removal.
