# 《少女前线》全系列高可信剧情考据系统 — 桌面三端部署手册（Windows / macOS / Linux）

本系统仅面向 **Desktop（Windows CUDA/Vulkan、macOS Apple Silicon Metal、Linux CUDA/ROCm/CPU）** 部署，严格维持四层隔离架构（**人类治理层 / LLM 决策调度层 / RAG 检索与索引层 / 数据库持久化底账层**），仅通过 `?mode=ro` 只读挂载 `cartridges/official_canon/`。

---

## 一、Embedding 4B 空间一致性铁律

> **绝对红线**：`cartridges/official_canon/vectors.lance/` 内全部 36,604 条三视角向量均由 `Qwen3-Embedding-4B`（1024 维 MRL）离线编码生成。  
> **严禁在任何桌面档位用 `Qwen3-Embedding-0.6B` 查询 4B 构建的向量库**（不同维度空间正交错位，余弦无意义）。  
> **`0.6B` 模型在本系统中仅限用作纯文本 `Qwen3-Reranker-0.6B` 重排器！**

---

## 二、桌面端运行档位与显存/内存对照表

| 运行档位 (`--profile`) | 启用推理组件 | 启用支柱 | 典型内存/显存需求 | 适用桌面设备 |
| --- | --- | --- | --- | --- |
| `full` | 4B Embedding + 4B Reranker | 支柱一 + 二 + 三 | 显存净增 `~4.4 GB`（或 Metal 统一内存 ≥ 16 GB） | RTX 5070 / CUDA / Apple Silicon |
| `balanced` | 4B Embedding + 0.6B Reranker | 支柱一 + 二 + 三 | 显存净增 `~3.2 GB` | 6 GB 显存笔记本 GPU |
| `cpu` | 本地 CPU 4B Embedding + 0.6B Reranker | 支柱一 + 二 + 三 | 系统 RAM ≥ 8 GB | 无独立显卡桌面端 / Linux 工作站 |
| `remote-sidecar` | 零本地算力，经环境变量直连远端 4B HTTP 边车 | 支柱一 + 二 + 三（按远端能力自动协商） | RAM `< 150 MB` | 局域网 / Tailscale 连家用主力机 |

---

## 三、桌面三端部署步骤（Windows / macOS / Linux）

### 1. 环境初始化（完整三支柱与网页浏览器支持）
```bash
git clone <repo-url> bee-sting && cd bee-sting
uv sync --all-packages --extra browser
uv run patchright install chromium
uv run python scripts/init_private_space.py
```

### 2. 自动探测与启动推理边车
```bash
# 查看推荐后端（Windows CUDA/Vulkan、macOS Metal、Linux CUDA/ROCm/CPU）
uv run python scripts/local_inference/sidecar.py doctor

# 推荐：使用 config/inference.local.yaml 的 profile=auto 自动按空闲显存切换 full / balanced / cpu
# 也可以显式指定 --profile full / --profile balanced / --profile cpu
uv run python scripts/local_inference/sidecar.py start --profile auto
uv run python scripts/local_inference/sidecar.py status
```

- **低显存与省内存模型下载**：显存紧张（空闲 `< 6.2 GB`）的桌面设备推荐运行 `uv run --no-project --with huggingface_hub python scripts/bootstrap.py models --profile balanced --mirror`，仅下载 `4B Embedding + 0.6B Reranker`，彻底规避 WDDM 共享显存溢出。
- **自定义本地路径与远程兼容 API**：复制 [`config/inference.example.yaml`](../config/inference.example.yaml) 为 `config/inference.local.yaml`，可在其中设置 `runtime.llama_server_path`（指向官方 CUDA 12.x 版，RTX 50/Blackwell 选 CUDA 12.8+），或将 `runtime.backend` 设为 `"remote"` 并填写远程 `embedder.base_url` / `reranker.base_url`、`api_key`、`timeout_sec` 与 `concurrency`，`sidecar.py start` 将自动跳过拉起本地进程。

### 3. 启动 MCP 网关（通过 `GFL_PROJECT_ROOT` 支持任意路径）
参考 [`config/mcp_config.example.json`](../config/mcp_config.example.json)，在 MCP 客户端配置中注入 `GFL_PROJECT_ROOT` 即可。

---

## 四、可选加速依赖降级说明

`gfl-engine` 仍将 `lancedb`、`pyarrow`、`igraph`、`numpy` 声明为可选扩展依赖（桌面环境推荐安装完整依赖 `[full]`）：
- **缺少 `lancedb` / `numpy`**：`MultiSpaceEngine` 零崩溃启动，自动在 `bonus_signals.degraded_modes` 披露 `pillar2_dependency_unavailable` 并由支柱一 + 支柱三平稳服务；
- **缺少 `igraph` / `pyarrow`**：支柱三自动切入基于只读 `index_p1.db` `chunk_entities` 的纯 Python 2-hop 实体共现降级模式，披露 `pillar3_igraph_unavailable_lite_fallback`。

---

## 五、常见问题排查（Troubleshooting）

1. **误传 0.6B Embedding 报错拦截**：`sidecar.py` 主动抛出 `ValueError` 是预期安全保护，请勿尝试覆盖或绕过。
2. **找不到 `llama-server` 或 NVIDIA CUDA 错配**：检查系统 `PATH`、在 `config/inference.local.yaml` 设置 `runtime.llama_server_path`，或设置环境变量 `GFL_LLAMA_SERVER=/path/to/llama-server`。Windows `winget install ggml.llamacpp` 默认提供 Vulkan 版；配备 NVIDIA 显卡用户建议从 `llama.cpp` Releases 下载官方 CUDA 12.x 版本（RTX 50/Blackwell 请选 CUDA 12.8+）并在 `bootstrap.py doctor` 中核查。
3. **`degraded_modes` 出现 `pillar2_dependency_unavailable` / `pillar3_igraph_unavailable_lite_fallback`**：表示当前环境按预期以纯 SQLite/Python 轻量模式运行；桌面端补全请执行 `uv sync --all-packages`。
4. **只读保护提示数据库不可写**：`official_canon/` 强制 `?mode=ro` 打开，任何笔记与悬案登记请先确认已运行 `scripts/init_private_space.py` 初始化可写 `cartridges/private_notes/`。
