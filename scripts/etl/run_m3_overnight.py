"""[WO-06-Overnight-Master-v3] M3 全云端无人值守一条龙编排脚本。

执行链路：Phase 0 微修 -> Stage 1 (Vertex AI) -> Stage 2 (Vertex AI + 单线程 igraph)
-> Stage 3 (纯云端 Colab A100->L4->T4 Qwen3-Embedding-4B) -> Stage 4 (卡带组装)。
严禁本地 GPU/多核高负载或阻塞式人类确认门禁。
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from gfl_compiler.m3.phase0_sync import run_phase0_sync
from gfl_compiler.m3.stage1_refine import run_stage1
from gfl_compiler.m3.stage2_openie import run_stage2
from gfl_compiler.m3.stage3_embed import run_stage3
from gfl_compiler.m3.stage4_cartridge import run_stage4
from gfl_compiler.m3.telemetry import BudgetGuard, LiveStatusBoard
from gfl_compiler.m3.vertex_client import VertexJsonRunner, create_vertex_client

REPO_ROOT = Path(__file__).resolve().parents[2]


def main() -> None:
    """无人值守顺序执行 M3 全流水线并导出运行报告。"""
    parser = argparse.ArgumentParser(description="[WO-06] M3 全云端无人值守编译编排器")
    parser.add_argument(
        "--credentials",
        type=Path,
        default=None,
        help="Vertex AI 服务账号凭证 JSON 路径（留空则使用 GOOGLE_APPLICATION_CREDENTIALS）",
    )
    parser.add_argument("--primary-model", type=str, default="gemini-4-neon")
    parser.add_argument("--location", type=str, default="global")
    parser.add_argument("--max-workers", type=int, default=12)
    parser.add_argument("--soft-usd", type=float, default=160.0)
    parser.add_argument("--hard-usd", type=float, default=185.0)
    parser.add_argument("--skip-stage3", action="store_true")
    args = parser.parse_args()

    budget = BudgetGuard(
        ledger_path=REPO_ROOT / "data" / "derived" / "vertex_cost_ledger.jsonl",
        repo_root=REPO_ROOT,
        soft_usd=args.soft_usd,
        hard_usd=args.hard_usd,
    )
    board = LiveStatusBoard(
        md_path=REPO_ROOT / "docs" / "m3_live_status.md",
        json_path=REPO_ROOT / "data" / "derived" / "m3_progress.json",
    )

    p0 = run_phase0_sync(repo_root=REPO_ROOT)
    client = create_vertex_client(credentials_path=args.credentials, location=args.location)
    runner = VertexJsonRunner(
        client=client,
        budget=budget,
        primary_model=args.primary_model,
        location=args.location,
    )

    s1 = run_stage1(
        repo_root=REPO_ROOT,
        runner=runner,
        budget=budget,
        board=board,
        max_workers=args.max_workers,
    )

    if budget.can_spend_more():
        s2 = run_stage2(
            repo_root=REPO_ROOT,
            runner=runner,
            budget=budget,
            board=board,
            max_workers=args.max_workers,
        )
    else:
        s2 = {"status": "SKIPPED_BUDGET_HARD_STOP"}

    if args.skip_stage3:
        s3 = {"status": "SKIPPED_BY_FLAG"}
    else:
        s3 = run_stage3(
            repo_root=REPO_ROOT,
            budget=budget,
            board=board,
        )

    s4 = run_stage4(
        repo_root=REPO_ROOT,
        budget=budget,
        board=board,
        stage3_result=s3,
    )

    summary = {
        "phase0": p0,
        "fast_model_resolved": runner.fast_model,
        "thinking_configs": {k: str(v) for k, v in runner._thinking_cache.items()},
        "batch_api_available": runner.batch_available,
        "stage1": s1,
        "stage2": s2,
        "stage3": s3,
        "stage4": s4,
        "budget": budget.summary(),
    }
    summary_path = REPO_ROOT / "data" / "derived" / "wo06_m3_run_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
