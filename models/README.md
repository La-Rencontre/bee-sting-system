# 本地 GGUF 推理模型目录

本目录不随 Git 仓库分发模型权重。请从 HuggingFace 下载所需 GGUF 模型并放入 `models/gguf/` 目录：

1. **Embedding（必选，与 `official_canon/vectors.lance` 1024 维 MRL 空间严格对齐）**
   - 仓库：`Qwen/Qwen3-Embedding-4B-GGUF`
   - 文件：`models/gguf/Qwen3-Embedding-4B-Q4_K_M.gguf`
   - 注意：严禁使用 `Qwen3-Embedding-0.6B` 查询 4B 向量库。

2. **Reranker（二选一）**
   - 满血桌面档（`--profile full`）：`mradermacher/Qwen3-Reranker-4B-GGUF` → `models/gguf/Qwen3-Reranker-4B.Q4_K_M.gguf`
   - 轻量/CPU 档（`--profile balanced` / `cpu`）：`Qwen3-Reranker-0.6B-GGUF` → `models/gguf/Qwen3-Reranker-0.6B-Q8_0.gguf`（或 `Q4_K_M`）

详细显存/内存档位与边车启动命令请参见 [../docs/deployment_cross_platform.md](../docs/deployment_cross_platform.md)。
