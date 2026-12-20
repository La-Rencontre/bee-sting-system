# bee-sting-system

**Language / 语言**: [简体中文](README.md) | **English**

### Girls' Frontline Franchise AI Lore & Story Research Assistant | 少女前线系列 AI 剧情考据助手

> **"Bee Sting" (*Bienenstich*)** — Originally the codename of the former East German Stasi intelligence network in *Girls' Frontline*.
>
> Named after it, this project is an **Agentic RAG & AI Lore Research Assistant** built specifically for the entire *Girls' Frontline* universe (*Girls' Frontline*, *Girls' Frontline 2: Exilium*, *Neural Cloud*, and *Reverse Collapse: Code Name Bakery*).

Designed for the pain points of researching massive fictional narratives (**22.6M+ characters** of story text, **1,227** active documents, a **1905–2112** chronology, cross-title character renames, and official retcons), the system is built on the **Model Context Protocol (MCP)** with a **four-layer vertical control chain** and a **three-pillar hybrid retrieval architecture**—solving macro-blindness, micro-hallucination, pronoun drift, flat "HR resume" characterization, and stale community knowledge.

> **Beginner Shortcut: Let an AI Agent Deploy It for You!**
> New to `uv`, MCP, or local GGUF sidecars? You don't have to troubleshoot commands by hand—simply send this repository URL (`https://github.com/La-Rencontre/bee-sting-system`) to **Antigravity, Claude Code, Cursor, Windsurf, or DSH** with the prompt below so the agent clones, downloads cartridges/models, picks the right GPU backend, runs `doctor`, and prints your MCP config:
>
> ```text
> Please read the README.en.md of https://github.com/La-Rencontre/bee-sting-system and deploy this project locally (e.g., ~/bee-sting-system or C:\bee-sting-system). Detect my OS and GPU to choose the optimal llama-server backend and model profile, download the v1.1.0 data and weights, install dependencies, start the sidecar, run bootstrap.py doctor, and generate the MCP client config for me.
> ```

> **Current Canon Cartridge Release: `v1.1.0` (2026-12) Highlights**
> - **Data Layer Updates**:
>   - Updated through *Girls' Frontline 2: Exilium* 3rd-Anniversary main chapter **Destiny's Final Track: Part I (`天命终轨·上篇`)**, event **Livestream Reconnect: World Sea (`直播重连世界海`)**, Doll stories for **Kuro / Lisbeth**, plus 8 revised story documents;
>   - Ingested **57** previously missing official classified intelligence & worldbuilding documents (including *Slovakia Salt Mine Survey Report / Operation Fimbul / AH0001*, *Case RE032 / Sokolov*, *Lviv Riot / STR-03A482*, and 4 verified scientist reference cards with full provenance notes);
>   - Extracted **720** previously unread ElmoLibrary codex & profile entries (194 *GFL2* weapons, 274 *GFL2* enemies, 249 *GFL1* enemies, and 3 missing `doll_meta` profiles for Lisbeth and Male/Female Commander);
>   - Completed safe in-place OCR repairs across *Official Artbooks 1 / 2 / 3* (14 section title fixes + 312 deterministic text fixes eliminating `塌液`/`EILD`/`愧圖`/`一一` OCR artifacts while keeping 100% of existing `record_id` and retcon anchors intact);
>   - Full corpus scale: **1,227** active documents / **536,244** raw units / **41,973** P1 chunks (**39,606** `Qwen3-Embedding-4B` three-view vector chunks) / **12,563** chapter-tree vectors / **71,176** HippoRAG 2 graph nodes (**471,481** edges, **108,228** OpenIE triples) / **4,334** curated Elmo media assets + **53** tactical campaign maps / **28** cross-title character equivalence groups (adding `Kuro ↔ MDR` and `Lisbeth ↔ Kar98k`).
> - **Script & Engine Layer Updates**:
>   - Cross-platform unified inference sidecar (`sidecar.py` + `inference_config.py`) with automatic **CUDA / Metal / ROCm / Vulkan / CPU / Remote API** detection and VRAM-aware `full` vs `balanced` selection (keeping both models on GPU on 8 GB laptops without shared-VRAM thrashing);
>   - Retrieval & reranking upgrades: Chinese question-filler stripping, unspaced entity resolution, explicit entity-grounding guardrail, and automatic low-relevance noise pruning in `brief_lore`;
>   - Local retrieval comparator `scripts/eval/simple_rag_ab.py` now supports `--workspace` (read-only mount of unreleased `data/derived/`), `--query ":brief ..."`, workspace-ahead startup warnings, and `--no-sidecar` pure lexical mode;
>   - Offline compiler upgrades: unified `JsonLlmRunner` (Vertex / OpenAI-Compat / Offline Batch), `h2`-hash pure delta Colab 4B encoding, reusable codex extractors in `elmo_extras.py`, and `release_cartridge.py` preflight gates + anti-nested dual `.tar.zst` packaging.

---

## Table of Contents

- [Part 1: For Users (Step-by-Step Deployment & Usage)](#part-1-for-users-step-by-step-deployment--usage)
  - [1. Hardware Profiles & Prerequisites](#1-hardware-profiles--prerequisites)
  - [2. Quick Start (6 Steps Out of the Box)](#2-quick-start-6-steps-out-of-the-box)
  - [3. Script Parameter & Tuning Cheat Sheet](#3-script-parameter--tuning-cheat-sheet)
  - [4. Everyday Usage & Prompt Examples](#4-everyday-usage--prompt-examples)
  - [5. Core Highlights](#5-core-highlights)
  - [6. FAQ](#6-faq)
- [Part 2: For Developers (Architecture & Compilation Pipeline)](#part-2-for-developers-architecture--compilation-pipeline)
  - [1. Architecture Overview & Four-Layer Control Chain](#1-architecture-overview--four-layer-control-chain)
  - [2. Five Asset Tiers & Canon Hierarchy](#2-five-asset-tiers--canon-hierarchy)
  - [3. Deep Dive into Core Mechanisms](#3-deep-dive-into-core-mechanisms)
  - [4. Repository Structure](#4-repository-structure)
  - [5. Incremental Static Ingest & Release Pipeline (v1.1.0)](#5-incremental-static-ingest--release-pipeline-v110)
- [Part 3: Acknowledgements](#part-3-acknowledgements)
- [Part 4: License & Non-Commercial Fan Disclaimer](#part-4-license--non-commercial-fan-disclaimer)

---

## Part 1: For Users (Step-by-Step Deployment & Usage)

### 1. Hardware Profiles & Prerequisites

#### Prerequisites (3 Tools Only)
1. **Git** (to clone this repository);
2. **[uv](https://docs.astral.sh/uv/)** (Python package & environment manager; automatically installs a compatible Python runtime);
3. **`llama-server`** (from `llama.cpp`, used for local embedding and reranking sidecars; skip if using a remote OpenAI-compatible API):
   - **Windows (NVIDIA GPU strongly recommended: CUDA build)**: Download the official **CUDA 12.x** release archive from [llama.cpp Releases](https://github.com/ggml-org/llama.cpp/releases) (CUDA 12.8+ for RTX 50 / Blackwell), extract it to an ASCII path (e.g., `bin/llama-cuda/`), and set `runtime.llama_server_path` in `config/inference.local.yaml`. Alternatively, `winget install ggml.llamacpp` installs the generic Vulkan build (also works on AMD/Intel GPUs);
   - **macOS (Apple Silicon Metal enabled automatically)**: `brew install llama.cpp`;
   - **Linux**: Install via your system package manager or download the CUDA / ROCm / Vulkan binary from `llama.cpp` Releases.

#### Local Inference Profiles (`--profile auto` automatically picks based on live free VRAM)

| Profile | Local GGUF Models | Recommended Free VRAM / RAM | Best For |
| --- | --- | --- | --- |
| **`full`** | `Qwen3-Embedding-4B` + `Qwen3-Reranker-4B` | **>= 6.2 GB** free VRAM | 12 GB / 16 GB+ discrete GPUs or Apple Silicon unified memory |
| **`balanced`** (Recommended for 8 GB laptops) | `Qwen3-Embedding-4B` + `Qwen3-Reranker-0.6B` | **3.5 – 6.2 GB** free VRAM | 8 GB GPUs under desktop load (both models stay fully on GPU without shared-memory thrashing) |
| **`cpu`** | Same (automatic CPU fallback) | **>= 16 GB** system RAM | Machines without a discrete GPU |
| **`remote`** | Skips local `llama-server` | No local VRAM required | Point `config/inference.local.yaml` to a remote OpenAI / vLLM / Ollama compatible API |

> **Disk Space Estimate**: Unpacked canon cartridge + media pack ~`2.4 GB`; `balanced` model weights ~`2.9 GB` (`full` ~`5.0 GB`); Python env + Patchright Chromium ~`1.2 GB`. Plan for **8–10 GB** of free disk space.

---

### 2. Quick Start (6 Steps Out of the Box)

The repository ships a cross-platform bootstrap script (`scripts/bootstrap.py`) supporting Windows, macOS, and Linux. Follow these 6 steps in order:

#### Step 1: Clone the Repository

```bash
git clone https://github.com/La-Rencontre/bee-sting-system.git
cd bee-sting-system
```

#### Step 2: Download Official Canon Cartridges & Media Pack (`v1.1.0`)

Downloads the core canon cartridge (`972.04 MiB`) and optional media pack (`577.04 MiB`) directly from GitHub Releases (zero `api.github.com` rate-limit consumption), verifies `SHA256SUMS.txt`, and extracts into `cartridges/official_canon/` (already verified files are skipped automatically):

```bash
# Recommended: download both core canon cartridge and media pack (~1.51 GiB)
uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --tag v1.1.0

# (Optional) GitHub proxy acceleration for mainland China
# uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --tag v1.1.0 --gh-proxy https://ghfast.top/

# (Optional) Limited disk space: pass --core-only for text + vectors + graph only (972.04 MiB, no images)
# uv run --no-project --with zstandard python scripts/bootstrap.py data --repo La-Rencontre/bee-sting-system --tag v1.1.0 --core-only
```

#### Step 3: Download Local Sidecar Model Weights

Embedding and reranking run locally with zero external LLM API token cost. Pass `--mirror` if you need `hf-mirror.com` (supports resuming):

```bash
# Option A: Recommended for 8 GB GPUs / tight VRAM (balanced: 4B Embed + 0.6B Rerank)
uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --profile balanced --mirror

# Option B: 12 GB+ GPUs / Apple Silicon (full: dual 4B models)
# uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --profile full --mirror
```

#### Step 4: Install Dependencies & Browser Runtime

Sync runtime Python dependencies and install the Patchright Chromium runtime (add `--with-compiler` only if you plan to run offline cartridge compilation):

```bash
uv run --no-project python scripts/bootstrap.py deps
```

*(Optional, recommended for NVIDIA GPUs)* Copy the local inference template to point to a CUDA `llama-server`, lock a profile, or configure a remote API:

```bash
# Windows PowerShell: Copy-Item config/inference.example.yaml config/inference.local.yaml
cp config/inference.example.yaml config/inference.local.yaml
```

#### Step 5: Start Local Sidecars & Run Diagnostics

```bash
# 1. Start local inference sidecars (--profile auto selects full/balanced and GPU layers from live VRAM)
uv run python scripts/local_inference/sidecar.py start

# 2. Run health diagnostics (checks cartridges, models, llama-server backend, sidecars, browser & AGENTS.md)
uv run python scripts/bootstrap.py doctor
```

Once every check reports `OK`, your local backend is ready (run `uv run python scripts/local_inference/sidecar.py stop` whenever you want to free GPU VRAM).

#### Step 6: Connect MCP & Point Your Harness Workspace to This Folder (Important!)

> **Most common first-time pitfall**: Full lore research relies on **both** the **MCP retrieval tools** and the repository's **`AGENTS.md` constitution + `.agents/skills/` workflows**. Make sure you complete both items below:

1. **Register the MCP server in your AI client / harness** (Antigravity, Claude Desktop, Claude Code, Cursor, Windsurf, DSH, etc.—aligned with [`config/mcp_config.example.json`](config/mcp_config.example.json); replace the directory path with your actual clone location, using forward slashes `/` on Windows):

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

   - `--no-sync --package gfl-mcp` ensures MCP startup directly reuses the runtime-only venv installed by `bootstrap.py deps` without triggering a workspace re-sync of `gfl-compiler`.
   - No `env` block is required by default: the server auto-resolves the repo root, `config/spaces.yaml` (falling back to `config/spaces.example.yaml`), `data/staging.db`, and `config/inference.local.yaml`. To override paths or point to a remote sidecar, optionally add `GFL_PROJECT_ROOT`, `GFL_SPACES_CONFIG`, `GFL_STAGING_DB`, `GFL_EMBED_API_BASE`, `GFL_RERANK_API_BASE`, and `GFL_RERANK_PROTOCOL` under `env`.

2. **Open / point your AI harness workspace to the cloned `bee-sting-system` folder**:
   - This ensures your host automatically loads `AGENTS.md` and `.agents/skills/` (macro plot research, lived-in character profiling, and data curation workflows).
   - For MCP-only clients without a workspace concept (e.g., Claude Desktop), attach `AGENTS.md` and `docs/SKILL_*.md` as Project Instructions.
3. **Quick Verification**: Ask a test question such as *"What happened during Operation Fimbul in the Slovakia Salt Mine Survey Report (AH0001)? Cite exact record anchors."* If the assistant invokes `search_lore` / `fetch_context` and returns exact `gfl2:tg_import:events_1124:...` anchors, you are all set!

---

### 3. Script Parameter & Tuning Cheat Sheet

#### ① Sidecar Lifecycle & Profile Flags (`scripts/local_inference/sidecar.py`)

```bash
# Auto-detect GPU backend and live free VRAM (default)
uv run python scripts/local_inference/sidecar.py start

# Override profile explicitly: full (dual 4B) / balanced (4B + 0.6B) / cpu
uv run python scripts/local_inference/sidecar.py start --profile balanced
uv run python scripts/local_inference/sidecar.py start --profile full
uv run python scripts/local_inference/sidecar.py start --profile cpu

# Check ports, backend, VRAM usage & health
uv run python scripts/local_inference/sidecar.py status

# Stop all background llama-server processes and free VRAM
uv run python scripts/local_inference/sidecar.py stop
```

#### ② Backend & VRAM Configuration (`config/inference.local.yaml`, gitignored)

Copy `config/inference.example.yaml` to `config/inference.local.yaml` to customize (precedence: `GFL_* env vars > CLI flags > config/inference.local.yaml > inference.yaml > inference.example.yaml`):

| Key | Allowed Values / Example | Purpose |
| --- | --- | --- |
| `runtime.backend` | `auto` / `cuda` / `metal` / `rocm` / `vulkan` / `cpu` / `remote` | Defaults to `auto`; set `remote` to skip local `llama-server` and call external APIs |
| `runtime.profile` | `auto` / `full` / `balanced` / `cpu` | Lock your preferred default profile |
| `runtime.llama_server_path` | `"C:/bee-sting/bin/llama-cuda/llama-server.exe"` | Point directly to an official CUDA / Metal / Vulkan `llama-server` binary |
| `runtime.gpu_layers` | `auto` or integer (e.g., `99` / `0`) | Control GPU layer offloading (`0` forces pure CPU) |
| `embedder.base_url` / `api_key` | `"http://127.0.0.1:18081/v1"` or remote URL | Configure remote OpenAI-compatible embedding endpoint & bearer key |
| `reranker.base_url` / `concurrency` | `"http://127.0.0.1:18082"`, `concurrency: 2` | Tune reranker endpoint, concurrency, and `timeout_sec` on slower hardware |

#### ③ Local RAG Retrieval Comparator (`scripts/eval/simple_rag_ab.py`)

Zero cloud LLM quota required—compare **[Group A: Pure Lexical Baseline]** vs **[Group B: 3-Pillar Hybrid RAG + Local Reranker]** interactively or via CLI:

```bash
# Interactive REPL (mounts published cartridges/official_canon/ by default)
uv run python scripts/eval/simple_rag_ab.py

# Single non-interactive query
uv run python scripts/eval/simple_rag_ab.py --query "Operation Fimbul AH0001"

# Run brief_lore chapter overview directly from CLI
uv run python scripts/eval/simple_rag_ab.py --query ":brief 直播重连世界海"

# Pure lexical mode without starting local sidecars (zero VRAM)
uv run python scripts/eval/simple_rag_ab.py --no-sidecar --query "白雪莉 魏丝"

# Developer mode: read-only mount unreleased workspace data/ledger.db + data/derived/
uv run python scripts/eval/simple_rag_ab.py --workspace
```

**Common CLI flags**: `-k / --limit <N>` (Top-K, default `5`), `--tier <N>` (`canon_max_tier`, default `50` covering all tiers including quarantined leaks & private notes; pass `30` for canon-only), `--space <all|official_canon|private_notes>`, `--batch <questions.txt>`, `--export-on-single`. Both search hits and `:brief` sections are sorted by `score` descending (highest-scoring matches on top).

**Interactive REPL commands**:
- Type any question directly for A/B comparison (optional prefixes: `detail:`, `macro:`, `rel:`, `xl:`, `vec:`, `graph:`, `lex:`)
- `:brief <query>`: Run `brief_lore` chronological chapter overview + causal subgraph
- `:show <index>`: Print full chunk text, DB chapter summary, and surrounding context (`-5/+20` lines)
- `:sim <index> [text|summary|blend]`: Cross-document vector jump from that hit's `record_id`
- `:tier <N>` / `:k <N>` / `:space <name>`: Adjust visibility tier, Top-K, or space filter live
- `:export [file]`: Export expanded Top-K context as a single-turn Vanilla RAG prompt (`data/derived/last_vanilla_prompt.md`)

---

### 4. Everyday Usage & Prompt Examples

Once connected to MCP (with `AGENTS.md` and `.agents/skills/` loaded), ask natural-language lore questions directly:

| Use Case | Example Prompt | What the System Does |
| --- | --- | --- |
| **Macro Plot & Chronology** | `Trace the full causal chain from the 2074 Mokosh unrest through Destiny's Final Track: Part I (2075).` | Calls `brief_lore` for year-ordered section summaries, then cross-checks details via `search_lore` and web articles |
| **Cross-Title Character Deep Dive** | `Analyze Lisbeth (Kar98k) across GFL1 and GFL2—her outer armor, inner vulnerability, and relationship with the Commander.` | Auto-expands `Kar98k ↔ Lisbeth` via `resolve_entities`, unpacks original dialogue subtext, avoids dry resume prose |
| **Classified Intel & World Lore** | `What happened during Operation Fimbul in the Slovakia Salt Mine Survey Report (AH0001)?` | Retrieves `Tier 15` transcribed official primary intel with exact `record_id` anchors and provenance notes |
| **Codex & Event Subplots** | `Explain the link between Taurida Group, ECHO-7, and C19 in Livestream Reconnect: World Sea, plus the 6P33 weapon lore.` | Searches scripts and `doc_type='codex'` entries, verifying surrounding context via `fetch_context` |
| **Portraits / CGs / Tactical Maps** | `Pull up Kuro's portraits and avatars across GFL1 (MDR), Neural Cloud, and GFL2 for visual comparison.` | Uses `search_media` + `fetch_media_asset` to export content-addressed local images |
| **Dynamic Ingestion of Private Notes** | `Please dynamically ingest [URL/document] into staging, using your multimodal capability to describe any images.` | Stages an idempotent proposal into `data/staging.db` for terminal approval via `uv run gfl-admin review` |

---

### 5. Core Highlights

| Core Capability | Pain Point Solved | How It Works |
| --- | --- | --- |
| **Three-Pillar Hybrid Retrieval** | Fragmented snippets lose macro arcs; pure lexical search misses paraphrases | Combines **Pillar 1 (SQLite FTS5 3D catalog/chronology)**, **Pillar 2 (LanceDB contextualized 3-view vectors)**, and **Pillar 3 (HippoRAG 2 `igraph` PPR multi-hop graph)**. |
| **Adaptive Local Sidecars** | Slow reranking, bloated context, or VRAM overflow on 8 GB laptops | Port `18081` serves `Qwen3-Embedding-4B`; `18082` serves `Qwen3-Reranker-4B` or `0.6B`; supports CUDA / Metal / ROCm / Vulkan / CPU / remote API with automatic VRAM profile selection. |
| **Live Web Deep Reading** | Local canon lacks latest community long-form analyses and wiki updates | Routes external reading through `mcp__gfl_lore__fetch_web_page` + `interact_web_page` (Patchright anti-detection, ruler-grid interaction, PTT/Wayback mirror fallback). |
| **Lived-In Character Profiling** | AI character essays often read like sterile HR resumes | Dedicated character skill enforces armor-vs-vulnerability contrasts, subtext translation of original quotes, private humanizing moments, and 28 cross-title equivalence groups. |
| **4-State Contradiction Model** | Official retcons and unreliable narrators break naive synthesis | Separates Confirmed Retcons, Character Perspective Bias, Open Narrative Gaps, and Tier Conflicts—surfaced concisely in a final disclosure block. |
| **Dual-Control `gfl-admin`** | Unchecked AI writes corrupt canon; manual curation is slow | Official canon is mounted `?mode=ro`; AI submits idempotent proposals via `propose_mutation` to `data/staging.db`, and humans inspect diffs and approve via `uv run gfl-admin review`. |

---

### 6. FAQ

#### Q1: What hardware is needed? Can an 8 GB laptop run smoothly?
- **8 GB Discrete GPU Laptops (Recommended: `balanced` profile)**: `sidecar.py start` defaults to `--profile auto`, automatically selecting `balanced` (`Qwen3-Embedding-4B` + `Qwen3-Reranker-0.6B`) whenever free VRAM is `< 6.2 GB`. Under NVIDIA CUDA both models stay 100% on GPU (~2 GB+ free VRAM left), completing `search_lore` in ~`1–2s`.
- **12 GB+ GPUs / Apple Silicon (`full` profile)**: Runs both full 4B models on GPU.
- **CPU or Remote API**: Falls back to CPU automatically (≥ 16 GB RAM recommended), or set `runtime.backend: remote` in `config/inference.local.yaml` for remote OpenAI-compatible endpoints.

#### Q2: What if downloads time out or hit rate limits?
- **Models**: Add `--mirror` (`scripts/bootstrap.py models --mirror`) to download via `hf-mirror.com` with resume support.
- **Static Cartridges**: `bootstrap.py data` uses direct GitHub Release URLs (zero `api.github.com` anonymous quota consumption). You can also add `--gh-proxy https://ghfast.top/`, or download manually from Releases and extract:

  ```bash
  mkdir -p cartridges
  tar --zstd -xf official_canon_core.tar.zst -C cartridges
  tar --zstd -xf official_canon_media.tar.zst -C cartridges
  ```

#### Q3: `llama-server` not found, or want to switch from Vulkan to NVIDIA CUDA?
- Copy `config/inference.example.yaml` to **`config/inference.local.yaml`** and set `runtime.llama_server_path` to the official CUDA `llama-server` executable (on Windows, `winget install ggml.llamacpp` ships the Vulkan build; switching NVIDIA GPUs to the official CUDA 12.x release yields multi-fold speedups).
- Run `uv run python scripts/bootstrap.py doctor` to verify backend alignment.

#### ~~Q4: How do I let the AI read quarantined leaks or datamined drafts (Tier 40)?~~ (Enabled by Default)
- **Enabled by Default**: Both the retrieval engine and `simple_rag_ab.py` now default to `canon_max_tier=50` (covering canon 10–25, quarantined drafts / 53 tactical maps at 40, and private notes at 50 without artificially throttling retrieval; pass `canon_max_tier=30` whenever strict canon-only filtering is desired). All non-canon tiers remain explicitly labeled and separated from canon in outputs.

#### Q5: How do I add my own private research notes or external sources?
Supports both **interactive LLM dynamic ingestion** and **local folder ingestion**:
1. **Interactive Dynamic Ingestion via LLM (Recommended)**: Pass a URL or local file to the assistant.
   - **Prompt Example**:
     > `请将[URL/文档]动态入库，利用你的原生多模态能力读图并进行简单描述。`
     > *(English: "Please dynamically ingest [URL/document] into the staging queue, using your native multimodal capability to read any images and add concise descriptions.")*
2. **Local Notes Folder**: Drop Markdown / TXT files into `data/private_notes/`.
3. **Terminal Dual-Control Review**:

   ```bash
   uv run gfl-admin list     # Show resolved staging.db absolute path & pending proposals
   uv run gfl-admin review   # Inspect diffs interactively and approve into private_notes (Tier 50)
   ```

#### Q6: Which web fetch tool is used? Can I use a third-party local fetch tool?
- By default, the system **disables the host's native fetch tool** (such as unauthenticated `web_fetch`) and routes all external page reading through `mcp__gfl_lore__fetch_web_page` + `interact_web_page` to handle anti-bot gates on NGA, IOP Wiki, PTT, and Zhihu.
- If you prefer a third-party fetch tool installed on your machine, **explicitly specify it in your prompt**.

#### Q7: How can I run a quick local RAG query test? Why wouldn't unreleased workspace edits show up by default?
- Start the sidecar, then run the built-in test script:

  ```bash
  uv run python scripts/eval/simple_rag_ab.py
  ```

- If you are developing/compiling new data in workspace `data/` before running Stage 4 publish to `cartridges/official_canon/`, the script prints a workspace-ahead notice on startup; pass `--workspace` to inspect the unreleased workspace directly.

---

## Part 2: For Developers (Architecture & Compilation Pipeline)

### 1. Architecture Overview & Four-Layer Control Chain

The system enforces a **four-layer vertical control chain** with strict read/write isolation and unidirectional workspace-to-cartridge publishing:

```text
+----------------------------------------------------------------------------------+
|                             Human Governance Layer                               |
|     AGENTS.md / SKILL.md / Three-Axis Review (static_ingest) / gfl-admin Review  |
+----------------------------------------------------------------------------------+
                                         | Strategic Constitution & Approval
                                         v
+----------------------------------------------------------------------------------+
|                        LLM Orchestration & Decision Layer                        |
|        Lead Researcher (Intent/Synthesis) <===> Subagents (Evidence Cards)       |
+----------------------------------------------------------------------------------+
                                         | Hybrid Queries / <=200-tok Bonus Signposts
                                         v
+----------------------------------------------------------------------------------+
|                        RAG Retrieval & Indexing Layer                            |
|  Pillar 1: Catalog (FTS5) | Pillar 2: 3-View Vectors (LanceDB) | Pillar 3: igraph|
|         Live Web Reader (Patchright) | Local/Remote Embed & Rerank Sidecars      |
+----------------------------------------------------------------------------------+
                                         | Read-Only Mount (?mode=ro) / Isolated Spaces
                                         v
+----------------------------------------------------------------------------------+
|                       Immutable Canon Ledger Layer                               |
| Official(10) | Primary Transcribed(15) | Artbook(20) | Leak(40) | Private(50)    |
+----------------------------------------------------------------------------------+
```

---

### 2. Five Asset Tiers & Canon Hierarchy

| Tier | Space / Key | Scope | Default Visibility & Policy |
| --- | --- | --- | --- |
| **Tier 10** | `official_canon` | In-game main story, events, Doll profiles, voices, weapon & enemy codices across *GFL1 / GFL2 / NC / RC* | **Default Core**: Highest canonical authority; immutable read-only cartridge. |
| **Tier 15** | `official_canon` (`tg_import`) | Community-transcribed official primary intelligence & worldbuilding records (53 docs: AH0001 / RE032 / STR-03A482, etc.) | **Default Core**: Sits between raw extraction (10) and Artbook OCR (20); full provenance recorded in `meta_json`. |
| **Tier 20** | `artbook` / scientist cards | Official *Artbooks 1 / 2 / 3* OCR-verified texts + 4 scientist reference cards (with verification notes) | **Default Core**: Official published & reference tier. |
| **Tier 25** | `bakery_legacy` | 2013 original *Codename: Bakery Girl* scripts and archives | **Default Core**: Historical evolution baseline. |
| **Tier 30** | `canon_max_tier=30` | Optional canon-only ceiling | **Optional Filter**: Default is `50` (all tiers visible); pass `30` for strict canon-only queries. |
| **Tier 40** | `leak` | Datamined/unimplemented drafts, early scripts, and 53 tactical campaign maps | **Visible by Default (Labeled)**: Included in default queries with explicit tier badges separated from canon. |
| **Tier 50** | `private_notes` | Community analyses, personal notes, and promoted dynamic lore | **Isolated Space**: Never mutates `official_canon`. |
| **Open Cases** | `open_cases` | Cross-title logic gaps, unclosed threads, and suspected retcons | **Sidecar Ledger**: Tracks open mysteries without altering canon. |

---

### 3. Deep Dive into Core Mechanisms

#### ① Three-Pillar Hybrid Retrieval
- **Pillar 1 · 3D Catalog & Lexical Index (SQLite FTS5)**: Combines custom `jieba` tokenization, Chinese question-filler stripping, 28 cross-title equivalence groups (`config/entity_equivalences.yaml`), and a `Timeline (1905–2112) × Entity × Book/Chapter Tree` index; `brief_lore` synthesizes year-ordered section overviews with low-relevance decoy pruning, while `browse_catalog` explores all three axes.
- **Pillar 2 · Contextualized Three-View Dense Vectors (LanceDB `float16[1024]`)**: Applies Contextual Retrieval (`context_prefix` + `summary_cn`) to populate `text_vec`, `summary_vec`, `meta_vec` (`39,606` rows), and chapter-level `tree_nodes` (`12,563` rows), tracked under the unified `h2` hash contract for pure delta encoding.
- **Pillar 3 · Cross-Chapter Knowledge Graph (HippoRAG 2 / `igraph` PPR)**: Offline OpenIE triple extraction (`71,176` nodes, `471,481` edges, `108,228` triples) paired with online Personalized PageRank to surface multi-hop cross-title links.

#### ② Cross-Platform Unified Sidecar (`inference_config.py` + `sidecar.py`)
- Config precedence: `GFL_* env vars > explicit CLI args > config/inference.local.yaml > config/inference.yaml > config/inference.example.yaml`.
- Auto-detects CUDA / Metal / ROCm / Vulkan / CPU and free VRAM, selects `full` vs `balanced`, locks the fastest rerank endpoint on first probe, enforces entity-grounding guardrails, and batches chapter quote reranking in `brief_lore`.

#### ③ Four-State Contradiction Model & OOP Runtime Tag Reflection
- Classifies conflicts into Confirmed Retcon, Character Perspective Bias, Open Narrative Gap, and Cross-Tier Conflict.
- All business tag semantics, allowed values, and disclosure rules are reflected at runtime via `bonus_signals.tag_definitions` (`≤ 200` tokens) and `inspect_tag_registry`.

#### ④ Dual-Control Write Gate
- `server.py` and `admin_cli.py` share unified staging path resolution (`GFL_STAGING_DB` / `GFL_PROJECT_ROOT` / source repo root auto-detection).
- AI tools only submit idempotent proposals via `preview_ingest_mutation` → `propose_mutation` to `data/staging.db`, requiring human terminal sign-off via `gfl-admin review`.

---

### 4. Repository Structure

```text
bee-sting-system/
├── .agents/                         # Agent skills (plot/character/curator), hooks & MCP config
├── cartridges/                      # Read-only static cartridges (downloaded from Releases)
│   ├── official_canon/              # ledger.db, index_p1.db, vectors.lance, hipporag/, media/
│   └── README.md
├── config/                          # Glossaries, equivalences, tag registry & config templates
│   ├── entity_equivalences.yaml     # 28 cross-title character equivalence groups
│   ├── gfl_glossary.yaml            # Lore terminology dictionary
│   ├── tag_registry.yaml            # OOP runtime tag rules registry
│   ├── inference.example.yaml       # Local/remote sidecar config template
│   ├── spaces.example.yaml          # Multi-space mount config template
│   └── sources.example.yaml         # Web fetcher proxy/site config template
├── data/                            # Mutable runtime & compilation workspace (gitignored)
│   ├── private_notes/               # Private research space (Tier 50)
│   └── staging.db                   # Dual-control staging database
├── docs/                            # Synchronized skill/agent docs & cross-platform guide
├── models/                          # Local GGUF weights directory (gitignored)
├── packages/
│   ├── compiler/                    # Offline ETL, 3-axis delta ingest, M3, codex/media & packager
│   ├── engine/                      # Three-pillar engine, inference config, reranker, registry
│   └── mcp_server/                  # FastMCP server, gfl-admin CLI & anti-bot web fetcher
├── scripts/
│   ├── bootstrap.py                 # Cross-platform setup (data / models / deps / doctor)
│   ├── build_agents_skeleton.py     # AGENTS.md builder & zero-drift verifier
│   ├── etl/                         # Static ingest, M3 runner, media ingest & release CLI
│   ├── eval/                        # Vector alignment & RAG test scripts (simple_rag_ab.py)
│   └── local_inference/             # Cross-platform sidecar lifecycle manager (sidecar.py)
├── AGENTS.md                        # Static global lore skeleton (token-budget & drift checked)
├── pyproject.toml                   # uv workspace definition
├── README.md                        # Default Chinese README
└── README.en.md                     # English README (this document)
```

---

### 5. Incremental Static Ingest & Release Pipeline (`v1.1.0`)

To compile a new official cartridge from updated ElmoLibrary data or custom corpora (first install compiler extras via `uv run --no-project python scripts/bootstrap.py deps --with-compiler`), the pipeline compiles incrementally inside `data/`, publishes unidirectionally to `cartridges/official_canon/`, and packages verified dual `.tar.zst` archives with zero baseline vector recomputation:

```text
[ElmoLibrary / inbox] ──► static_ingest.py scan + export-brief (delta scan & 3-axis gap brief)
                                │
                                ▼
                  Three-Axis Proposal JSON + validate-and-stage --approve (backup + stage to data/)
                                │
                                ▼
                  run_m3_overnight.py (unified JsonLlmRunner: Vertex / OpenAI-Compat / Offline Batch)
                   ├─ Stage 1: Context refinement & summaries ──► data/enrichments/enrichments.db
                   └─ Stage 2: OpenIE triples + local igraph ──► data/derived/hipporag/
                                │
                                ▼
                  export-colab-job ──► Colab GPU 4B delta encode ──► import-colab-job (h2 hash merge)
                                │
                                ▼
                  ingest_elmo_media.py ──► Stage 4 publish ──► release_cartridge.py (gates + dual .tar.zst)
```

Core CLI sequence:

```bash
# 1) Delta scan and export 3-axis gap brief (optional --exclude-doc-ids)
uv run python scripts/etl/static_ingest.py scan \
  --elmo-dir <ELMO_SITE_DATA_DIR> \
  --ledger data/ledger.db \
  --out-dir data/runs/my_release \
  --source-name my_release
uv run python scripts/etl/static_ingest.py export-brief --run-dir data/runs/my_release

# 2) Dry-run validate 3-axis proposal (pass --approve once 0 errors to stage into data/)
uv run python scripts/etl/static_ingest.py validate-and-stage \
  --run-dir data/runs/my_release \
  --proposal data/runs/my_release/three_axis_proposal.json \
  --workspace-dir data

# 3) M3 Stage 1/2 incremental enrichment & workspace HippoRAG rebuild (supports --dry-run & --max-budget-usd)
uv run python scripts/etl/run_m3_overnight.py \
  --llm-backend openai --base-url https://api.deepseek.com --model deepseek-flash \
  --max-concurrency 20 --timeout-sec 300 --max-budget-usd 5.0 \
  --skip-phase0 --skip-stage3 --skip-stage4

# 4) Export Colab delta job -> encode on Colab GPU -> validate & merge into data/derived
uv run python scripts/etl/static_ingest.py export-colab-job \
  --baseline-cartridge data/derived \
  --delta-manifest data/runs/my_release/delta_manifest.json \
  --out-dir data/colab_jobs/my_delta
# (After running run_embed_remote.py on Colab GPU and downloading outputs to data/colab_jobs/my_delta_out:)
uv run python scripts/etl/static_ingest.py import-colab-job \
  --job-output data/colab_jobs/my_delta_out \
  --workspace-vectors data/derived/vectors.lance \
  --workspace-hipporag data/derived/hipporag \
  --baseline-cartridge data/derived \
  --tombstones data/colab_jobs/my_delta/tombstones.json

# 5) Incremental media ingest -> Stage 4 publish (disconnect running MCP clients first on Windows) -> dual .tar.zst release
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

## Part 3: Acknowledgements

1. **Elmo Library ([elmolibrary.com](https://elmolibrary.com/#))** — For long-term preservation, categorization, and open access to story scripts, voices, chapter trees, and character archives across all four *Girls' Frontline* titles.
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
