"""薄壳 FastMCP stdio 协议网关（严格暴露 7 个正交原语，严禁导入 admin_cli 或 gfl_compiler）。"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import sqlite3
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, Literal

from fastmcp import FastMCP
from fastmcp.utilities.types import Image as FastMCPImage
from PIL import Image as PILImage

from gfl_engine import MultiSpaceEngine
from gfl_engine.space_registry import resolve_space_ledger_path
from gfl_mcp.paths import (
    resolve_ledger_db_path,
    resolve_project_root,
    resolve_spaces_config_path,
    resolve_staging_db_path,
)
from gfl_mcp.proposals import preview_ingest_mutation as _preview_ingest_impl
from gfl_mcp.proposals import propose_mutation as _propose_mutation_impl
from gfl_mcp.web_fetcher import WebPageSessionManager


def _resolve_repo_root() -> Path:
    return resolve_project_root()


REPO_ROOT = _resolve_repo_root()

STAGING_INIT_SQL = """
PRAGMA journal_mode = WAL;
CREATE TABLE IF NOT EXISTS mutation_proposals (
    proposal_id INTEGER PRIMARY KEY AUTOINCREMENT,
    idempotency_key TEXT NOT NULL UNIQUE,
    op_type TEXT NOT NULL,
    target_store TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    rationale TEXT NOT NULL,
    audit_diff_json TEXT NOT NULL DEFAULT '{}',
    review_status TEXT NOT NULL DEFAULT 'pending',
    reviewer_note TEXT,
    created_at TEXT NOT NULL,
    reviewed_at TEXT
);
"""


def _resolve_paths() -> tuple[Path, Path, Path]:
    root = _resolve_repo_root()
    return (
        resolve_spaces_config_path(repo_root=root),
        resolve_staging_db_path(repo_root=root),
        resolve_ledger_db_path(repo_root=root),
    )


def create_mcp_server(
    *,
    spaces_config_path: Path | None = None,
    staging_db_path: Path | None = None,
    ledger_db_path: Path | None = None,
    private_ledger_db_path: Path | None = None,
    agents_md_path: Path | None = None,
    embed_url: str | None = None,
    rerank_url: str | None = None,
    warmup_on_start: bool = True,
    preview_root: Path | None = None,
) -> FastMCP:
    """构建并返回一个薄壳 FastMCP 实例，挂载多空间引擎、lifespan 异步预热与核心工具。"""
    repo_root = _resolve_repo_root()
    preview_base = (preview_root or repo_root).resolve()
    def_spaces, def_staging, def_ledger = _resolve_paths()
    cfg_path = spaces_config_path or def_spaces
    st_path = staging_db_path or def_staging

    engine = MultiSpaceEngine(
        spaces_config_path=cfg_path,
        repo_root=repo_root,
        embed_url=embed_url,
        rerank_url=rerank_url,
        agents_md_path=agents_md_path,
    )
    lg_path = ledger_db_path or (
        engine.official_dir / "ledger.db" if engine.official_dir else def_ledger
    )
    priv_dir = engine.private_spaces.get("private_notes") or (
        next(iter(engine.private_spaces.values())) if engine.private_spaces else None
    )
    priv_lg_path = private_ledger_db_path or (
        resolve_space_ledger_path(priv_dir) if priv_dir else None
    )
    web_mgr = WebPageSessionManager(repo_root=repo_root)

    @contextlib.asynccontextmanager
    async def _lifespan(_server: FastMCP) -> AsyncIterator[dict[str, Any]]:
        warmup_info: dict[str, Any] = {}
        if warmup_on_start:
            warmup_info = await asyncio.to_thread(engine.warmup)
        try:
            yield {"warmup": warmup_info}
        finally:
            await asyncio.to_thread(web_mgr.close_all)

    mcp = FastMCP(
        name="gfl-lore-assistant",
        lifespan=_lifespan,
        instructions=(
            "《少女前线》全系列高可信剧情考据网关（只读挂载正史卡带与可控私有动态空间）。"
            "请遵守 bonus_signals.tag_definitions 中的运行时处理规则与跨作实证门禁，"
            "支持多轮跨源深挖与图文互证。"
        ),
    )

    @mcp.tool()
    def resolve_entities(names: list[str]) -> dict[str, Any]:
        """跨作实体别名归一化（如 416/可露凯、UMP45/莱娅、Jefuty/洁芙缇），解析合并重定向。"""
        items = engine.resolve_entities(names)
        return {
            "payload": items,
            "bonus_signals": {
                "query_count": len(names),
                "resolved_count": len(items),
                "degraded_modes": [],
            },
        }

    @mcp.tool()
    def browse_catalog(
        axis: Literal["work", "entity", "time"],
        node_id: str | None = None,
        work: str | None = None,
        node_level: Literal["work", "doc_type", "doc", "section"] | None = None,
        entity_id: str | None = None,
        year_min: int | None = None,
        year_max: int | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """沿作品书册目录树（work）/ 实体跨作场景（entity）/ 双轨时间轴（time）浏览导航节点。"""
        res = engine.browse_catalog(
            axis,
            node_id=node_id,
            work=work,
            node_level=node_level,
            entity_id=entity_id,
            year_min=year_min,
            year_max=year_max,
            limit=limit,
        )
        res_out = dict(res)
        res_out["staging_db_path"] = str(st_path.resolve())
        return {
            "payload": res_out,
            "bonus_signals": {
                "axis": axis,
                "item_count": len(res.get("items") or []),
                "degraded_modes": [],
            },
        }

    @mcp.tool()
    def search_lore(
        query: str = "",
        mode: Literal["hybrid", "lexical", "vector", "graph", "similar"] = "hybrid",
        query_intent: Literal[
            "auto", "factual_detail", "macro_summary", "entity_relation", "cross_lingual"
        ] = "auto",
        works: list[str] | None = None,
        entity_ids: list[str] | None = None,
        spaces: list[str] | None = None,
        canon_max_tier: int = 50,
        year_min: int | None = None,
        year_max: int | None = None,
        limit: int = 8,
        max_tokens: int = 4000,
        seed_record_id: str | None = None,
        vector_view: Literal["text", "summary", "blend"] = "text",
        exclude_same_doc: bool = True,
    ) -> dict[str, Any]:
        """跨空间三支柱检索，返回正文载荷与轻量反射路标（bonus_signals）。

        `hybrid` 内部已融合 BM25 词法、向量语义与重排，是常规与多词检索的默认首选；
        `lexical` 为纯词法精确匹配，仅适用于单个精确专名、编号或已知逐字原句
        （严禁将多词概念描述传给 `lexical`）；`vector` / `graph` / `similar`
        分别对应纯向量、图谱扩散与按 `seed_record_id` 执行的切片向量跳跃。
        """
        env = engine.search_lore(
            query,
            mode=mode,
            query_intent=query_intent,
            works=works,
            entity_ids=entity_ids,
            spaces=spaces,
            canon_max_tier=canon_max_tier,
            year_min=year_min,
            year_max=year_max,
            limit=limit,
            max_tokens=max_tokens,
            seed_record_id=seed_record_id,
            vector_view=vector_view,
            exclude_same_doc=exclude_same_doc,
        )
        return env.model_dump(mode="json")

    @mcp.tool()
    def brief_lore(
        query: str,
        works: list[str] | None = None,
        canon_max_tier: int = 50,
        max_sections: int = 5,
        quotes_per_section: int = 2,
        max_tokens: int = 3500,
    ) -> dict[str, Any]:
        """零云端 Token 动态剧情速览：按编年顺序输出相关章节摘要、跨作因果子图与章内定点原台词。"""
        env = engine.brief_lore(
            query,
            works=works,
            canon_max_tier=canon_max_tier,
            max_sections=max_sections,
            quotes_per_section=quotes_per_section,
            max_tokens=max_tokens,
        )
        return env.model_dump(mode="json")

    @mcp.tool()
    def fetch_context(
        record_id: str,
        end_record_id: str | None = None,
        before_lines: int = 10,
        after_lines: int = 10,
        include_translations: bool = True,
        max_tokens: int = 3000,
    ) -> dict[str, Any]:
        """按 record_id 与可选 end_record_id 回溯底账前后文、多语对照、媒体指针及热覆写。

        before_lines 与 after_lines 可按实际语境调节；命中视觉记录时附带 media_asset_detail。
        """
        ctx = engine.fetch_context(
            record_id,
            end_record_id=end_record_id,
            before_lines=before_lines,
            after_lines=after_lines,
            include_translations=include_translations,
            max_tokens=max_tokens,
        )
        bonus: dict[str, Any] = {
            "space_id": ctx.get("space_id", "official_canon"),
            "used_tokens": ctx.get("used_tokens", 0),
            "max_tokens": ctx.get("max_tokens", max_tokens),
            "truncated": ctx.get("truncated", False),
            "degraded_modes": [],
        }
        drift = engine.check_skeleton_drift()
        if drift:
            bonus["skeleton_drift_warning"] = drift
        return {"payload": ctx, "bonus_signals": bonus}

    @mcp.tool()
    def inspect_tag_registry(
        tag_keys: list[str] | None = None,
        namespace: str | None = None,
        space_id: str | None = None,
    ) -> dict[str, Any]:
        """运行时反射检查语义标签的描述、合法取值范围(allowed_values)与动态处理规则。"""
        reg = engine.inspect_tag_registry(
            tag_keys=tag_keys,
            namespace=namespace,
            space_id=space_id,
        )
        return {
            "payload": reg,
            "bonus_signals": {
                "count": reg["count"],
                "degraded_modes": [],
            },
        }

    @mcp.tool()
    def list_open_cases(
        status: str | None = None,
        entity_id: str | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        """查询旁挂在可写动态空间中的悬案观察簿（open_cases），追踪待定未解剧情线索。"""
        cases = engine.list_open_cases(status=status, entity_id=entity_id, limit=limit)
        return {
            "payload": {"count": len(cases), "items": cases},
            "bonus_signals": {
                "count": len(cases),
                "degraded_modes": [],
            },
        }

    @mcp.tool()
    def propose_mutation(
        op_type: str,
        target_store: str,
        payload: dict[str, Any],
        rationale: str,
        idempotency_key: str,
        force: bool = False,
    ) -> dict[str, Any]:
        """唯一隔离写口：仅向 staging.db 提交修改提案与确定性碰撞体检，严禁直改只读底账。

        既有 op_type：UPDATE_ALIAS / MERGE_ENTITY / ADD_TAG_ASSERTION / REGISTER_TAG /
        ADD_RETCON_LINK / UPSERT_OPEN_CASE / PROMOTE_DYNAMIC_LORE / ADD_ENTITY /
        UPDATE_RECORD_STATUS。

        文档级 CRUD op_type（payload 为 IngestMutation 字段，可含 attachments）：
        UPSERT_DOCUMENT（新增/整体覆盖）/ PATCH_DOCUMENT（局部修订）/
        DELETE_DOCUMENT（默认软删，delete_mode=hard 物理删除）/ RESTORE_DOCUMENT（恢复软删）/
        ATTACH_MEDIA（挂载本地图片与图注）。推荐默认 target_store="private_notes"；
        修改 official_canon 前必须先调用 preview_ingest_mutation 预检并经用户确认。
        """
        st_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(str(st_path))) as sconn:
            sconn.executescript(STAGING_INIT_SQL)
        res = _propose_mutation_impl(
            op_type=op_type,
            target_store=target_store,
            payload=payload,
            rationale=rationale,
            idempotency_key=idempotency_key,
            staging_db_path=st_path,
            ledger_db_path=lg_path,
            private_ledger_db_path=priv_lg_path,
            repo_root=repo_root,
            spaces_config_path=cfg_path,
            force=force,
        )
        res_out = dict(res)
        res_out["staging_db_path"] = str(st_path.resolve())
        return {
            "payload": res_out,
            "bonus_signals": {
                "next_step": "需由人类运行 gfl-admin review 终审后方可生效",
                "staging_only": True,
                "degraded_modes": [],
            },
        }

    @mcp.tool()
    def preview_ingest_mutation(
        op_type: str,
        target_store: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """只读预检文档级变更（UPSERT/PATCH/DELETE/RESTORE_DOCUMENT、ATTACH_MEDIA）。

        不写 staging.db；返回校验结果、目标文档现状、影响面估算、
        searchable_text_missing 等告警；official_canon 附带高危提示，需用户确认后再提案。
        """
        res = _preview_ingest_impl(
            op_type,
            target_store,
            payload,
            repo_root=repo_root,
            spaces_config=cfg_path,
        )
        res_out = dict(res)
        res_out["staging_db_path"] = str(st_path.resolve())
        return {
            "payload": res_out,
            "bonus_signals": {
                "staging_only": False,
                "read_only_preview": True,
                "degraded_modes": [],
            },
        }

    @mcp.tool(output_schema=None)
    def fetch_media_asset(
        asset_id: str,
        space_id: str | None = None,
        export_for_display: bool = False,
    ) -> Any:
        """按 asset_id 读取已入库媒体原图（展示请传 export_for_display=True 以返回预览路径）。"""
        info = engine.get_media_asset(asset_id, space_id=space_id)
        if info is None:
            return {
                "found": False,
                "asset_id": asset_id,
                "file_available": False,
                "error": "media_asset_not_found",
                "notice": f"未在账本中找到媒体资产 `{asset_id}`。",
            }
        if not info.get("file_available") or not info.get("resolved_path"):
            pack_name = info.get("media_pack_name", "official_canon_media")
            return {
                "found": True,
                "asset_id": info["asset_id"],
                "space_id": info.get("space_id", "official_canon"),
                "work": info.get("work"),
                "asset_role": info.get("asset_role"),
                "file_available": False,
                "resolved_path": None,
                "relative_path": info.get("relative_path"),
                "source_archive": info.get("source_archive"),
                "paired_caption": info.get("paired_caption"),
                "vlm_summary_cn": info.get("vlm_summary_cn"),
                "width": info.get("width"),
                "height": info.get("height"),
                "size_bytes": info.get("size_bytes"),
                "media_pack_name": pack_name,
                "notice": (
                    f"该资源属于可选媒体包 `{pack_name}`，"
                    "暂未在本地部署原图文件，无法返回图像内容。"
                ),
            }

        fpath = Path(str(info["resolved_path"]))
        raw_bytes = fpath.read_bytes()
        ext = str(info.get("file_ext") or fpath.suffix.lstrip(".")).lower()
        fmt = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp", "gif": "gif"}.get(
            ext, "png"
        )
        # 若原图超过 3.5 MB，柔和缩放/转存防止触发 MCP 客户端载荷上限；常规图零损直出
        scaled = False
        if len(raw_bytes) > 3_500_000 or fmt not in {"png", "jpeg", "webp", "gif"}:
            with PILImage.open(fpath) as im:
                im.thumbnail((2048, 2048))
                buf = io.BytesIO()
                out_fmt = "webp" if fmt == "webp" else "png"
                im.save(buf, format=out_fmt.upper())
                raw_bytes = buf.getvalue()
                fmt = out_fmt
                scaled = True

        display_meta: dict[str, str] = {}
        if export_for_display:
            sha_hex = str(info.get("sha256") or "")
            if not sha_hex:
                sha_hex = hashlib.sha256(fpath.read_bytes()).hexdigest()
            sha_prefix = sha_hex[:16]
            preview_dir = preview_base / ".cache" / "media_preview"
            preview_dir.mkdir(parents=True, exist_ok=True)
            cand_png = preview_dir / f"{sha_prefix}.png"
            cand_jpg = preview_dir / f"{sha_prefix}.jpg"
            if cand_png.is_file():
                preview_path = cand_png
            elif cand_jpg.is_file():
                preview_path = cand_jpg
            else:
                with PILImage.open(fpath) as pim:
                    has_alpha = False
                    if "A" in pim.getbands():
                        lo_a, _hi_a = pim.getchannel("A").getextrema()
                        has_alpha = lo_a < 255
                    elif pim.mode == "P" and "transparency" in pim.info:
                        rgba_im = pim.convert("RGBA")
                        lo_a, _hi_a = rgba_im.getchannel("A").getextrema()
                        has_alpha = lo_a < 255
                        if has_alpha:
                            pim = rgba_im
                    if max(pim.size) > 1400:
                        pim.thumbnail((1400, 1400), PILImage.Resampling.LANCZOS)
                    if has_alpha:
                        preview_path = cand_png
                        pim.save(preview_path, format="PNG", optimize=True)
                    else:
                        preview_path = cand_jpg
                        if pim.mode != "RGB":
                            pim = pim.convert("RGB")
                        pim.save(preview_path, format="JPEG", quality=88, optimize=True)
            resolved_preview = preview_path.resolve()
            abs_disp = str(resolved_preview)
            rel_disp = f".cache/media_preview/{resolved_preview.name}"
            preview_uri = resolved_preview.as_uri()
            alt_txt = str(
                info.get("paired_caption")
                or Path(str(info.get("source_archive") or info["asset_id"])).stem
            )
            display_meta = {
                "display_path": abs_disp,
                "display_relative_path": rel_disp,
                "preview_uri": preview_uri,
                "markdown_embed": f"![{alt_txt}]({preview_uri})",
            }

        meta_summary = {
            "found": True,
            "file_available": True,
            "asset_id": info["asset_id"],
            "space_id": info.get("space_id", "official_canon"),
            "work": info.get("work"),
            "asset_role": info.get("asset_role"),
            "relative_path": info.get("relative_path"),
            "source_archive": info.get("source_archive"),
            "paired_caption": info.get("paired_caption"),
            "width": info.get("width"),
            "height": info.get("height"),
            "size_bytes": info.get("size_bytes"),
            "transferred_bytes": len(raw_bytes),
            "scaled_for_transport": scaled,
            **display_meta,
        }
        return [
            json.dumps(meta_summary, ensure_ascii=False),
            FastMCPImage(data=raw_bytes, format=fmt),
        ]

    @mcp.tool()
    def search_media(
        query: str | None = None,
        doc_id: str | None = None,
        entity_id: str | None = None,
        work: str | None = None,
        asset_role: str | None = None,
        space_id: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """检索已入库 CG / 立绘等媒体资产元数据与本地可用状态（可配合 fetch_media_asset 取图）。"""
        capped_limit = max(1, min(int(limit), 100))
        res = engine.search_media(
            query=query,
            doc_id=doc_id,
            entity_id=entity_id,
            work=work,
            asset_role=asset_role,
            space_id=space_id,
            limit=capped_limit,
        )
        items = res.get("items") or []
        avail_cnt = sum(1 for it in items if it.get("file_available"))
        res_out = dict(res)
        res_out["staging_db_path"] = str(st_path.resolve())
        return {
            "payload": res_out,
            "bonus_signals": {
                "count": res.get("count", len(items)),
                "total_matched": res.get("total_matched", len(items)),
                "available_count": avail_cnt,
                "role_counts": res.get("role_counts", {}),
                "degraded_modes": [],
            },
        }

    @mcp.tool(output_schema=None)
    async def fetch_web_page(
        url: str,
        max_chars: int = 12000,
        render_js: Literal["auto", "always", "never"] = "auto",
    ) -> Any:
        """读取外部网页正文的唯一指定工具（严禁调用宿主原生 web_fetch）。

        具备桌面代理、反检测、站点适配与本地凭证，优于无凭证易 403/验证码的原生 web_fetch；
        请传入目标站点规范直链（勿传入 vertexaisearch.cloud.google.com/grounding-api-redirect/
        等搜索引擎/Grounding 重定向代理短链），
        调用方式：mcp__gfl_lore__fetch_web_page(url, render_js="auto")。
        遇 blocked=True 且 needs_interaction=True 时返回 session_id 与 100px 标尺图，
        供 mcp__gfl_lore__interact_web_page 交互解锁（纯文本代理跳过交互）；
        若确认无法解锁或 needs_interaction=False，切换替代公开信源继续检索。
        """
        try:
            meta, png_bytes = await asyncio.to_thread(
                web_mgr.fetch_page,
                url,
                max_chars=max_chars,
                render_js=render_js,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "tier": "validation",
                "url": url,
                "blocked": True,
                "reason": "ssrf_or_invalid_url",
                "error": str(exc),
                "session_id": None,
            }
        if png_bytes:
            return [
                json.dumps(meta, ensure_ascii=False),
                FastMCPImage(data=png_bytes, format="png"),
            ]
        return meta

    @mcp.tool(output_schema=None)
    async def interact_web_page(
        session_id: str,
        action: Literal["click", "type", "drag", "scroll"],
        text: str | None = None,
        points: list[list[int]] | None = None,
        max_chars: int = 12000,
    ) -> Any:
        """在本地浏览器活跃会话中执行正常页面交互（点击/输入/拖拽/滚动）并返回新正文与截图。

        当 mcp__gfl_lore__fetch_web_page 返回 blocked=True 且 needs_interaction=True
        （附 session_id 与 100px 标尺图）时，结合截图坐标调用本工具解锁正文；
        若确认无法解锁（或当前模型无视觉看图能力），改用替代公开信源继续检索。
        """
        try:
            meta, png_bytes = await asyncio.to_thread(
                web_mgr.interact,
                session_id,
                action,
                text=text,
                points=points,
                max_chars=max_chars,
            )
        except ValueError as exc:
            return {
                "ok": False,
                "tier": "tier3_interact",
                "session_id": session_id,
                "blocked": True,
                "reason": "ssrf_or_invalid_url",
                "error": str(exc),
            }
        if png_bytes:
            return [
                json.dumps(meta, ensure_ascii=False),
                FastMCPImage(data=png_bytes, format="png"),
            ]
        return meta

    return mcp

    @mcp.tool()
    def open_web_login(url: str, timeout_sec: int = 180) -> dict[str, Any]:
        """仅用户同意登录时调用：弹可见窗口登录并保存 Cookie（不返回明文）。"""
        return web_mgr.login_and_capture_cookies(url, timeout_sec=timeout_sec)


def main() -> None:
    """FastMCP stdio 协议网关入口。"""
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
