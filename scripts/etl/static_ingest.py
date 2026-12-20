"""阶段 2B-1 静态增量入库统一 CLI：扫描 / 三轴导出 / LLM 草案 / 审签落盘 / 哈希迁移 / 媒体对齐。"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from gfl_compiler.ingest.adapters import load_inbox_mutations
from gfl_compiler.ingest.elmo_diff_adapter import (
    analyze_three_axis_gaps,
    diff_elmo_candidates,
    load_raw_elmo_book_candidates,
    write_elmo_review_report,
)
from gfl_compiler.ingest.schema import IngestMutation
from gfl_compiler.ingest.three_axis_schema import (
    ThreeAxisEnrichmentProposal,
    apply_three_axis_and_stage,
)
from gfl_compiler.ingest.workspace_ops import (
    migrate_cartridge_hashes,
    sync_media_to_workspace,
)
from gfl_compiler.m3.llm_runner import (
    JsonLlmRunner,
    OfflineBatchDeferredError,
    create_llm_runner,
)
from gfl_compiler.m3.stage3_embed import (
    export_colab_embed_job,
    import_colab_embed_job,
)

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _default_run_dir() -> Path:
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    return PROJECT_ROOT / "data" / "staging_runs" / f"run_{ts}"


def _print_json(payload: dict[str, Any]) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2))


def _parse_exclude_doc_ids(raw_items: list[str] | None) -> set[str]:
    out: set[str] = set()
    for entry in raw_items or ():
        for part in str(entry).split(","):
            cleaned = part.strip()
            if cleaned:
                out.add(cleaned)
    return out


def run_scan(
    *,
    ledger_path: Path,
    out_dir: Path,
    elmo_dir: Path | None = None,
    inbox_dir: Path | None = None,
    config_dir: Path | None = None,
    source_name: str = "elmolibrary",
    exclude_doc_ids: set[str] | None = None,
) -> dict[str, Any]:
    """段 1：扫描原始 ElmoLibrary/site/data 与/或 inbox/，输出四桶差量与三轴缺口清单。"""
    if elmo_dir is None and inbox_dir is None:
        raise ValueError("scan 至少需要提供 --elmo-dir 或 --inbox 之一")

    excluded = {x.strip() for x in (exclude_doc_ids or set()) if x.strip()}
    candidates: list[IngestMutation] = []
    aux_meta: dict[str, Any] = {}
    if elmo_dir is not None:
        elmo_muts, aux_meta = load_raw_elmo_book_candidates(
            Path(elmo_dir), ledger_db_path=Path(ledger_path)
        )
        candidates.extend(elmo_muts)
    if inbox_dir is not None:
        inbox_muts = load_inbox_mutations(
            Path(inbox_dir),
            space_id="official_canon",
            validation_mode="flexible",
        )
        candidates.extend(inbox_muts)

    excluded_matched: list[str] = []
    if excluded:
        filtered: list[IngestMutation] = []
        for m in candidates:
            if m.doc_id in excluded:
                excluded_matched.append(m.doc_id)
            else:
                filtered.append(m)
        candidates = filtered

    report = diff_elmo_candidates(
        Path(ledger_path),
        candidates,
        source_name=source_name,
    )
    gaps = analyze_three_axis_gaps(
        diff_report=report,
        ledger_db_path=Path(ledger_path),
        config_dir=Path(config_dir) if config_dir else None,
        aux_meta=aux_meta,
    )

    odir = Path(out_dir)
    odir.mkdir(parents=True, exist_ok=True)

    # diff_report.json（剥离大文本 mutation，仅保留审阅元数据）
    diff_summary = {
        "source_name": report.source_name,
        "counts": report.counts,
        "blocked_count": len(report.blocked),
        "docs": [
            d.model_dump(mode="json", exclude={"mutation"})
            for d in report.docs
        ],
    }
    diff_json_path = odir / "diff_report.json"
    diff_json_path.write_text(
        json.dumps(diff_summary, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # candidates.json（仅保存 NEW / MODIFIED 的完整 IngestMutation，供 export-brief 与 stage 使用）
    delta_muts = [
        d.mutation.model_dump(mode="json")
        for d in report.docs
        if d.bucket in {"NEW", "MODIFIED"} and d.mutation is not None
    ]
    cands_path = odir / "candidates.json"
    cands_path.write_text(
        json.dumps(delta_muts, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    gaps_path = odir / "three_axis_gaps.json"
    gaps_path.write_text(
        json.dumps(gaps, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    report_md_path = write_elmo_review_report(report, odir / "scan_report.md")

    return {
        "run_dir": str(odir.resolve()),
        "counts": report.counts,
        "blocked_count": len(report.blocked),
        "delta_candidates": len(delta_muts),
        "excluded_doc_ids": sorted(excluded_matched),
        "gaps_summary": {
            "missing_year_docs": len(gaps["missing_year_docs"]),
            "unbound_speakers": len(gaps["unbound_speakers"]),
            "cross_work_entity_candidates": len(gaps["cross_work_entity_candidates"]),
            "orphan_media_assets": len(gaps["orphan_media_assets"]),
            "new_media_dirs": len(gaps["new_media_dirs"]),
            "candidate_glossary_terms": len(gaps["candidate_glossary_terms"]),
        },
        "outputs": {
            "diff_report_json": str(diff_json_path.resolve()),
            "candidates_json": str(cands_path.resolve()),
            "three_axis_gaps_json": str(gaps_path.resolve()),
            "scan_report_md": str(report_md_path.resolve()),
        },
    }


def export_llm_brief(
    *,
    run_dir: Path,
    max_head_lines: int = 8,
    max_tail_lines: int = 6,
    max_docs: int = 30,
) -> dict[str, Any]:
    """段 2 轨道 A：导出供对话 Agent / 人工阅读的轻量样本包与 JSON Schema / 模板。"""
    rdir = Path(run_dir).resolve()
    gaps_path = rdir / "three_axis_gaps.json"
    cands_path = rdir / "candidates.json"
    if not gaps_path.is_file() or not cands_path.is_file():
        raise FileNotFoundError(
            f"run-dir 缺少 scan 产物（three_axis_gaps.json / candidates.json）: {rdir}"
        )

    gaps = json.loads(gaps_path.read_text(encoding="utf-8"))
    raw_cands = json.loads(cands_path.read_text(encoding="utf-8"))
    candidates = [IngestMutation.model_validate(item) for item in raw_cands]

    lines: list[str] = [
        f"# 静态增量入库 · 三轴元数据补全简报（{rdir.name}）",
        "",
        "## 1. 差量总览",
        "",
        f"- 差量统计：`{json.dumps(gaps.get('diff_counts', {}), ensure_ascii=False)}`",
        f"- 缺年份文档数：{len(gaps.get('missing_year_docs') or [])}",
        f"- 未绑定高频说话人数：{len(gaps.get('unbound_speakers') or [])}",
        f"- 疑似跨作同人候选：{len(gaps.get('cross_work_entity_candidates') or [])}",
        f"- 孤儿媒体资产：{len(gaps.get('orphan_media_assets') or [])}",
        f"- 新增候选专名术语：{len(gaps.get('candidate_glossary_terms') or [])}",
        "",
        "## 2. 新增 / 变更文档目录与首尾节选",
        "",
    ]

    for mut in candidates[:max_docs]:
        unit_list = [u for sec in mut.sections for u in sec.units if u.text_primary.strip()]
        lines.append(f"### `{mut.doc_id}` — {mut.title_cn}")
        lines.append(
            f"- 作品：`{mut.work}` | 类型：`{mut.doc_type}` | 权威层：`{mut.canon_tier}` "
            f"| 年份：`{mut.story_year_min}..{mut.story_year_max}` | 章节数：{len(mut.sections)}"
        )
        sec_titles = [s.section_title_cn or s.section_id or "" for s in mut.sections[:10]]
        if sec_titles:
            lines.append(f"- 章节目录：{' / '.join(sec_titles)}")
        if unit_list:
            head = unit_list[:max_head_lines]
            tail = unit_list[-max_tail_lines:] if len(unit_list) > max_head_lines else []
            lines.append("- **开头节选**：")
            for u in head:
                sp = f"[{u.speaker_raw}] " if u.speaker_raw else ""
                lines.append(f"  - {sp}{u.text_primary[:160]}")
            if tail:
                lines.append("- **结尾节选**：")
                for u in tail:
                    sp = f"[{u.speaker_raw}] " if u.speaker_raw else ""
                    lines.append(f"  - {sp}{u.text_primary[:160]}")
        lines.append("")

    if len(candidates) > max_docs:
        lines.append(f"_（其余 {len(candidates) - max_docs} 篇已省略，详见 `candidates.json`）_")
        lines.append("")

    lines.extend(
        [
            "## 3. 待补全三轴缺口摘要",
            "",
            "### 3.1 缺失年份文档",
        ]
    )
    for item in (gaps.get("missing_year_docs") or [])[:40]:
        lines.append(
            f"- `{item['doc_id']}` ({item['work']}, {item['bucket']})：{item['title_cn']}"
        )
    if not gaps.get("missing_year_docs"):
        lines.append("- _无_")

    lines.extend(["", "### 3.2 未绑定高频说话人（Top 30）"])
    for item in (gaps.get("unbound_speakers") or [])[:30]:
        lines.append(
            f"- `{item['speaker_raw']}`（出现 {item['count']} 次，作品：{item['works']}，"
            f"样例：{item['sample_doc_ids'][:3]}）"
        )
    if not gaps.get("unbound_speakers"):
        lines.append("- _无_")

    lines.extend(["", "### 3.3 疑似跨作同人候选"])
    for item in (gaps.get("cross_work_entity_candidates") or [])[:20]:
        lines.append(
            f"- `{item['candidate_name']}` ~ `{item['matched_entity_id']}` "
            f"({item['matched_canonical_cn']}) [{item['match_reason']}]"
        )
    if not gaps.get("cross_work_entity_candidates"):
        lines.append("- _无_")

    lines.extend(["", "### 3.4 新增高频专名术语候选"])
    for item in (gaps.get("candidate_glossary_terms") or [])[:30]:
        lines.append(
            f"- `{item['term']}`（出现 {item['count']} 次，样例：{item['sample_doc_ids'][:3]}）"
        )
    if not gaps.get("candidate_glossary_terms"):
        lines.append("- _无_")

    lines.extend(
        [
            "",
            "## 4. 产出规范",
            "",
            "- 请严格按照同目录下的 `three_axis_proposal.schema.json` 输出合法 JSON；",
            "- 严禁写入 `sys.*` 标签，严禁在任何字段持久化 `chunk_id`；",
            "- 完成后运行 `static_ingest.py validate-and-stage --run-dir <dir> --proposal <json>` "
            "进行只读干跑校验，人工确认后再加 `--approve` 落盘。",
            "",
        ]
    )

    brief_path = rdir / "llm_brief.md"
    brief_path.write_text("\n".join(lines), encoding="utf-8")

    schema_path = rdir / "three_axis_proposal.schema.json"
    schema_path.write_text(
        json.dumps(ThreeAxisEnrichmentProposal.model_json_schema(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    template = ThreeAxisEnrichmentProposal(
        run_id=rdir.name,
        author="llm_agent",
        rationale="请填写本次三轴补全的考据依据摘要",
    ).model_dump(mode="json")
    template_path = rdir / "three_axis_proposal.template.json"
    template_path.write_text(
        json.dumps(template, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    return {
        "run_dir": str(rdir),
        "brief_path": str(brief_path),
        "brief_chars": len(brief_path.read_text(encoding="utf-8")),
        "schema_path": str(schema_path),
        "template_path": str(template_path),
        "candidate_docs": len(candidates),
    }


THREE_AXIS_SYSTEM_PROMPT = (
    "你是《少女前线》全系列考据知识库的静态入库三轴元数据架构师。"
    "请根据输入的差量简报与缺口清单，返回符合 ThreeAxisEnrichmentProposal 的单一 JSON 对象：\n"
    "1. 作品/来源轴（work_source_patches）：补全 display_order / canon_tier / retcon_links；\n"
    "2. 实体/别名/等价/术语轴（entities / entity_aliases / entity_equivalences / glossary_terms）："
    "补全高频未绑定说话人、跨作同人与专名术语；\n"
    "3. 时间线/叙事顺序轴（timeline_patches）：依据正文明确线索填 story_year_min/max 与编年摘要；\n"
    "硬红线：严禁输出任何 sys.* 标签，严禁在任何字段持久化 chunk_id。"
)


def draft_three_axis_with_runner(
    *,
    run_dir: Path,
    out_path: Path | None = None,
    dry_run: bool = False,
    runner: Callable[[str, dict[str, Any]], dict[str, Any]] | JsonLlmRunner | None = None,
) -> dict[str, Any]:
    """段 2 轨道 B：API 自动草案入口（已接入统一 JsonLlmRunner，兼容自定义 callable）。"""
    rdir = Path(run_dir).resolve()
    brief_path = rdir / "llm_brief.md"
    if not brief_path.is_file():
        export_llm_brief(run_dir=rdir)
    brief_text = brief_path.read_text(encoding="utf-8")
    schema = ThreeAxisEnrichmentProposal.model_json_schema()
    est_input_tokens = max(1, len(brief_text) // 2)
    target_out = Path(out_path) if out_path else (rdir / "three_axis_proposal.draft.json")

    if dry_run or (isinstance(runner, JsonLlmRunner) and runner.dry_run):
        extra_est: dict[str, Any] = {}
        if isinstance(runner, JsonLlmRunner):
            extra_est = runner.estimate_workload(
                prompt_chars_list=[len(THREE_AXIS_SYSTEM_PROMPT) + len(brief_text)],
                chunk_counts=[8],
                avg_output_tokens_per_chunk=250,
                repo_root=PROJECT_ROOT,
            )
        return {
            "dry_run": True,
            "run_dir": str(rdir),
            "brief_path": str(brief_path),
            "brief_chars": len(brief_text),
            "est_input_tokens": est_input_tokens,
            "target_out": str(target_out.resolve()),
            "runner_configured": runner is not None,
            **extra_est,
        }

    if runner is None:
        raise RuntimeError(
            "未配置 LLM Runner。请传入 --llm-backend (vertex|openai|offline_batch)，"
            "或传 --dry-run 预估成本，或用 export-brief 产出的 llm_brief.md 交由 Agent 生成提案。"
        )

    if isinstance(runner, JsonLlmRunner):
        user_prompt = (
            f"{brief_text}\n\n"
            f"【目标 JSON Schema 摘要】：\n"
            f"{json.dumps(schema, ensure_ascii=False)[:4000]}"
        )
        try:
            raw_resp, used_model, usage = runner.call_json(
                stage="draft_three_axis",
                batch_id=f"three_axis:{rdir.name}",
                system_prompt=THREE_AXIS_SYSTEM_PROMPT,
                user_prompt=user_prompt,
                high_value=True,
                max_output_tokens=8192,
                validator=lambda obj: ThreeAxisEnrichmentProposal.model_validate(obj) and None,
            )
        except OfflineBatchDeferredError as exc:
            return {
                "dry_run": False,
                "deferred_offline": True,
                "run_dir": str(rdir),
                "message": str(exc),
                "requests_jsonl": str(getattr(runner, "requests_jsonl_path", "")),
            }
    else:
        raw_resp = runner(brief_text, schema)
        used_model = "custom_callable"
        usage = {}

    proposal = ThreeAxisEnrichmentProposal.model_validate(raw_resp)
    target_out.parent.mkdir(parents=True, exist_ok=True)
    target_out.write_text(
        json.dumps(proposal.model_dump(mode="json"), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {
        "dry_run": False,
        "run_dir": str(rdir),
        "model_id": used_model,
        "usage": usage,
        "proposal_path": str(target_out.resolve()),
        "summary": {
            "work_source_patches": len(proposal.work_source_patches),
            "entities": len(proposal.entities),
            "entity_aliases": len(proposal.entity_aliases),
            "timeline_patches": len(proposal.timeline_patches),
            "glossary_terms": len(proposal.glossary_terms),
        },
    }


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="static_ingest.py",
        description="阶段 2B-1 静态增量入库与三轴 LLM 协作工具链",
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    # 1) scan
    ps = sub.add_parser(
        "scan", help="扫描原始 ElmoLibrary/site/data 或 inbox 产出四桶差量与三轴缺口"
    )
    ps.add_argument("--elmo-dir", type=Path, default=None, help="ElmoLibrary/site/data 目录")
    ps.add_argument("--inbox", type=Path, default=None, help="外部文档 inbox 目录")
    ps.add_argument(
        "--ledger",
        type=Path,
        default=PROJECT_ROOT / "cartridges" / "official_canon" / "ledger.db",
        help="基准只读 ledger.db",
    )
    ps.add_argument("--config-dir", type=Path, default=PROJECT_ROOT / "config")
    ps.add_argument("--out-dir", type=Path, default=None, help="输出 run 目录")
    ps.add_argument("--source-name", default="elmolibrary")
    ps.add_argument(
        "--exclude-doc-ids",
        action="append",
        default=[],
        help="可选：排除指定 doc_id（支持逗号分隔或多次传入，供版本截断使用）",
    )

    # 2) export-brief
    pb = sub.add_parser("export-brief", help="导出轻量三轴样本简报与 JSON Schema / 模板")
    pb.add_argument("--run-dir", type=Path, required=True)
    pb.add_argument("--max-head-lines", type=int, default=8)
    pb.add_argument("--max-tail-lines", type=int, default=6)
    pb.add_argument("--max-docs", type=int, default=30)

    # 3) draft-three-axis
    pd = sub.add_parser(
        "draft-three-axis", help="调用统一 JsonLlmRunner 自动生成三轴提案草案（支持 --dry-run）"
    )
    pd.add_argument("--run-dir", type=Path, required=True)
    pd.add_argument("--out", type=Path, default=None)
    pd.add_argument(
        "--llm-backend",
        choices=("vertex", "openai", "offline_batch"),
        default=None,
        help="LLM 后端（vertex / openai / offline_batch）",
    )
    pd.add_argument("--base-url", type=str, default=None)
    pd.add_argument("--api-key", type=str, default=None)
    pd.add_argument("--model", type=str, default=None)
    pd.add_argument("--max-budget-usd", type=float, default=10.0)
    pd.add_argument("--offline-mode", choices=("export", "import"), default="export")
    pd.add_argument("--offline-requests", type=Path, default=None)
    pd.add_argument("--offline-responses", type=Path, default=None)
    pd.add_argument("--dry-run", action="store_true")

    # 4) validate-and-stage
    pv = sub.add_parser("validate-and-stage", help="确定性校验三轴提案并（--approve 时）落盘工作态")
    pv.add_argument("--run-dir", type=Path, required=True)
    pv.add_argument("--proposal", type=Path, required=True)
    pv.add_argument(
        "--workspace-dir",
        type=Path,
        default=PROJECT_ROOT / "data" / "staging_workspace",
    )
    pv.add_argument(
        "--index-p1",
        type=Path,
        default=None,
        help="显式指定工作态 index_p1.db 路径（默认自动识别 index_p1.db 或 derived/index_p1.db）",
    )
    pv.add_argument("--config-dir", type=Path, default=PROJECT_ROOT / "config")
    pv.add_argument("--approve", action="store_true", help="显式人工批准写入工作态（默认仅干跑）")
    pv.add_argument("--allow-official-canon", action="store_true")
    pv.add_argument("--backups-root", type=Path, default=None)
    pv.add_argument("--space-id", default="official_canon")

    # 5) migrate-hashes
    pm = sub.add_parser(
        "migrate-hashes", help="无损回填存量统一版 embed_hash / tree_hash / node_hash"
    )
    pm.add_argument("--cartridge-dir", type=Path, required=True)
    pm.add_argument("--index-p1", type=Path, default=None)
    pm.add_argument("--enrichments", type=Path, default=None)
    pm.add_argument("--apply", action="store_true", help="真正写盘回填（默认干跑）")
    pm.add_argument("--embed-model-id", default="Qwen/Qwen3-Embedding-4B")
    pm.add_argument("--embed-dim", type=int, default=1024)

    # 6) sync-media-to-workspace
    psm = sub.add_parser(
        "sync-media-to-workspace",
        help="只读核验并可控同步 official_canon 媒体表与双轨锚点至工作态",
    )
    psm.add_argument(
        "--source-cartridge",
        type=Path,
        default=PROJECT_ROOT / "cartridges" / "official_canon",
    )
    psm.add_argument("--workspace-ledger", type=Path, default=PROJECT_ROOT / "data" / "ledger.db")
    psm.add_argument(
        "--workspace-index",
        type=Path,
        default=PROJECT_ROOT / "data" / "derived" / "index_p1.db",
    )
    psm.add_argument("--apply", action="store_true", help="真正执行同步（默认仅只读比对）")
    psm.add_argument("--backups-root", type=Path, default=None)

    # 7) export-colab-job
    pej = sub.add_parser(
        "export-colab-job",
        help="导出 Colab 增量（或全量）向量计算作业包（含 job_manifest.json 与 tombstones.json）",
    )
    pej.add_argument(
        "--workspace-index",
        type=Path,
        default=PROJECT_ROOT / "data" / "derived" / "index_p1.db",
    )
    pej.add_argument("--workspace-ledger", type=Path, default=PROJECT_ROOT / "data" / "ledger.db")
    pej.add_argument(
        "--workspace-hipporag",
        type=Path,
        default=PROJECT_ROOT / "data" / "derived" / "hipporag",
    )
    pej.add_argument(
        "--baseline-cartridge",
        type=Path,
        default=PROJECT_ROOT / "cartridges" / "official_canon",
    )
    pej.add_argument(
        "--enrichments",
        type=Path,
        default=PROJECT_ROOT / "data" / "enrichments" / "enrichments.db",
    )
    pej.add_argument("--delta-manifest", type=Path, default=None)
    pej.add_argument("--out-dir", type=Path, required=True)
    pej.add_argument("--full-rebuild", action="store_true")
    pej.add_argument("--embed-model-id", default="Qwen/Qwen3-Embedding-4B")
    pej.add_argument("--embed-dim", type=int, default=1024)

    # 8) import-colab-job
    pij = sub.add_parser(
        "import-colab-job",
        help="先校验 SHA-256/维度/L2/NaN 再增量合并 Colab 向量回传包至工作态",
    )
    pij.add_argument("--job-output", type=Path, required=True, help="Colab 回传目录或 .tar.gz")
    pij.add_argument(
        "--workspace-vectors",
        type=Path,
        default=PROJECT_ROOT / "data" / "derived" / "vectors.lance",
    )
    pij.add_argument(
        "--workspace-hipporag",
        type=Path,
        default=PROJECT_ROOT / "data" / "derived" / "hipporag",
    )
    pij.add_argument(
        "--baseline-cartridge",
        type=Path,
        default=PROJECT_ROOT / "cartridges" / "official_canon",
    )
    pij.add_argument("--tombstones", type=Path, default=None)
    pij.add_argument("--full-rebuild", action="store_true")
    pij.add_argument("--allow-official-canon", action="store_true")
    pij.add_argument("--embed-dim", type=int, default=1024)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.cmd == "scan":
        out_dir = args.out_dir or _default_run_dir()
        res = run_scan(
            ledger_path=args.ledger,
            out_dir=out_dir,
            elmo_dir=args.elmo_dir,
            inbox_dir=args.inbox,
            config_dir=args.config_dir,
            source_name=args.source_name,
            exclude_doc_ids=_parse_exclude_doc_ids(args.exclude_doc_ids),
        )
        _print_json(res)
        return 0

    if args.cmd == "export-brief":
        res = export_llm_brief(
            run_dir=args.run_dir,
            max_head_lines=args.max_head_lines,
            max_tail_lines=args.max_tail_lines,
            max_docs=args.max_docs,
        )
        _print_json(res)
        return 0

    if args.cmd == "draft-three-axis":
        llm_runner = None
        if args.llm_backend:
            llm_runner = create_llm_runner(
                backend=args.llm_backend,
                repo_root=PROJECT_ROOT,
                max_budget_usd=args.max_budget_usd,
                primary_model=args.model,
                base_url=args.base_url,
                api_key=args.api_key,
                offline_mode=args.offline_mode,
                requests_jsonl_path=args.offline_requests
                or (args.run_dir / "three_axis_requests.jsonl"),
                responses_jsonl_path=args.offline_responses,
                dry_run=args.dry_run,
            )
        res = draft_three_axis_with_runner(
            run_dir=args.run_dir,
            out_path=args.out,
            dry_run=args.dry_run,
            runner=llm_runner,
        )
        _print_json(res)
        return 0

    if args.cmd == "validate-and-stage":
        raw_prop = json.loads(Path(args.proposal).read_text(encoding="utf-8"))
        proposal = ThreeAxisEnrichmentProposal.model_validate(raw_prop)
        res = apply_three_axis_and_stage(
            run_dir=args.run_dir,
            proposal=proposal,
            workspace_dir=args.workspace_dir,
            index_p1_path=args.index_p1,
            config_dir=args.config_dir,
            approve=args.approve,
            allow_official_canon=args.allow_official_canon,
            backups_root=args.backups_root,
            space_id=args.space_id,
        )
        _print_json(res)
        return 0 if res["validation"]["ok"] else 2

    if args.cmd == "migrate-hashes":
        res = migrate_cartridge_hashes(
            args.cartridge_dir,
            index_p1_path=args.index_p1,
            enrichments_path=args.enrichments,
            dry_run=not args.apply,
            embed_model_id=args.embed_model_id,
            embed_dim=args.embed_dim,
        )
        _print_json(res)
        return 0

    if args.cmd == "sync-media-to-workspace":
        res = sync_media_to_workspace(
            source_cartridge_dir=args.source_cartridge,
            workspace_ledger_path=args.workspace_ledger,
            workspace_index_p1_path=args.workspace_index,
            apply=args.apply,
            backups_root=args.backups_root,
        )
        _print_json(res)
        return 0

    if args.cmd == "export-colab-job":
        res = export_colab_embed_job(
            workspace_index_path=args.workspace_index,
            out_job_dir=args.out_dir,
            baseline_cartridge_dir=args.baseline_cartridge,
            workspace_hipporag_dir=args.workspace_hipporag,
            workspace_ledger_path=args.workspace_ledger,
            enrichments_path=args.enrichments,
            delta_manifest_path=args.delta_manifest,
            full_rebuild=args.full_rebuild,
            embed_model_id=args.embed_model_id,
            embed_dim=args.embed_dim,
        )
        _print_json(res)
        return 0

    if args.cmd == "import-colab-job":
        res = import_colab_embed_job(
            job_output_path=args.job_output,
            workspace_vectors_lance=args.workspace_vectors,
            workspace_hipporag_dir=args.workspace_hipporag,
            baseline_cartridge_dir=args.baseline_cartridge,
            tombstones_path=args.tombstones,
            full_rebuild=args.full_rebuild,
            allow_official_canon=args.allow_official_canon,
            embed_dim=args.embed_dim,
        )
        _print_json(res)
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
