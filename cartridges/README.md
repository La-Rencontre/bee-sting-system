# 卡带存储目录（GitHub Release 资产包挂载点）

本目录不随 Git 仓库分发数据文件。

## 1. 官方正史静态卡带（`official_canon/`）
请从 GitHub Release 下载以下附件并解压至本目录：
1. **`official_canon_core.tar.zst`**（必选核心卡带）：解压后得到 `cartridges/official_canon/`（含只读 `ledger.db`、`index_p1.db`、`vectors.lance/`、`hipporag/` 与 `manifest.json` / `media_manifest.json`）。
2. **`official_canon_media.tar.zst`**（可选媒体图片包）：解压后合并至 `cartridges/official_canon/media/`，用于剧情 CG 与角色立绘原图查看及托管预览；未部署时系统会自动以纯文本/元数据说明优雅降级。

## 2. 私有动态考据空间（`private_notes/`）
初始化空的可写私有空间（用于存放悬案观察簿 `open_cases` 与个人考据笔记）：
```bash
uv run python scripts/init_private_space.py
```
首次通过 `gfl-admin review` 批准私有提案时，系统也会按需自动懒初始化该空间。
