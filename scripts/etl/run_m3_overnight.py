"""[WO-06-Overnight-Master-v3] M3 全云端无人值守一条龙编排脚本。

执行链路：Phase 0 微修 -> Stage 1 (Vertex AI) -> Stage 2 (Vertex AI + 单线程 igraph)
-> Stage 3 (纯云端 Colab A100->L4->T4 Qwen3-Embedding-4B) -> Stage 4 (卡带组装)。
严禁本地 GPU/多核高负载或阻塞式人类确认门禁。
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path

from gfl_compiler.m3.llm_runner import create_llm_runner
from gfl_compiler.m3.phase0_sync import run_phase0_sync
from gfl_compiler.m3.stage1_refine import run_stage1
from gfl_compiler.m3.stage2_openie import run_stage2
from gfl_compiler.m3.stage3_embed import run_stage3
from gfl_compiler.m3.stage4_cartridge import run_stage4
from gfl_compiler.m3.telemetry import BudgetGuard, LiveStatusBoard

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_local_dotenv(repo_root: Path) -> None:
    """将本地 .env 注入当前进程环境变量（仅填充未设置键，严禁回显明文）。"""
    env_path = repo_root / ".env"
    if not env_path.is_file():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        ln = raw.strip()
        if not ln or ln.startswith("#") or "=" not in ln:
            continue
        k, v = ln.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and val:
            os.environ.setdefault(key, val)


def main() -> None:
    """无人值守顺序执行 M3 全流水线并导出运行报告。"""
    _load_local_dotenv(REPO_ROOT)
    parser = argparse.ArgumentParser(description="[WO-06 / 2B-2] M3 多后端统一编译编排器")
    parser.add_argument(
        "--llm-backend",
        choices=("vertex", "openai", "offline_batch"),
        default="vertex",
        help="Stage 1/2 推理后端（vertex / openai / offline_batch）",
    )
    parser.add_argument("--base-url", type=str, default=None, help="OpenAI 兼容接口 base_url")
    parser.add_argument("--api-key", type=str, default=None, help="OpenAI 兼容接口 api_key")
    parser.add_argument(
        "--credentials",
        type=Path,
        default=None,
        help="Vertex AI 服务账号凭证 JSON 路径（留空则使用 GOOGLE_APPLICATION_CREDENTIALS）",
    )
    parser.add_argument(
        "--primary-model",
        "--model",
        dest="primary_model",
        type=str,
        default=None,
        help="主力模型名称（如 deepseek-flash / gemini-2.5-pro）",
    )
    parser.add_argument("--fast-model", type=str, default=None)
    parser.add_argument("--location", type=str, default="global")
    parser.add_argument(
        "--max-workers",
        "--max-concurrency",
        dest="max_workers",
        type=int,
        default=12,
        help="Stage 1/2 并发度上限",
    )
    parser.add_argument(
        "--timeout-sec",
        type=float,
        default=300.0,
        help="单次 LLM 请求读超时秒数（思考模式建议 240–300）",
    )
    parser.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="可选覆盖最小 max_tokens（DeepSeek 思考模式默认 >= 32768）",
    )
    parser.add_argument(
        "--max-budget-usd",
        type=float,
        default=185.0,
        help="显式预算硬顶（美元），替代旧版硬编码阈值",
    )
    parser.add_argument("--soft-budget-ratio", type=float, default=0.85)
    parser.add_argument("--cost-ledger", type=Path, default=None)
    parser.add_argument("--ledger", type=Path, default=REPO_ROOT / "data" / "ledger.db")
    parser.add_argument(
        "--index-p1", type=Path, default=REPO_ROOT / "data" / "derived" / "index_p1.db"
    )
    parser.add_argument(
        "--enrichments",
        type=Path,
        default=REPO_ROOT / "data" / "enrichments" / "enrichments.db",
    )
    parser.add_argument(
        "--hipporag-out-dir",
        type=Path,
        default=REPO_ROOT / "data" / "derived" / "hipporag",
    )
    parser.add_argument("--offline-mode", choices=("export", "import"), default="export")
    parser.add_argument("--offline-requests", type=Path, default=None)
    parser.add_argument("--offline-responses", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true", help="仅预估 Token 与成本，零调用零写库")
    parser.add_argument("--skip-phase0", action="store_true")
    parser.add_argument("--skip-stage3", action="store_true")
    parser.add_argument("--skip-stage4", action="store_true")
    args = parser.parse_args()

    hard_usd = max(0.01, float(args.max_budget_usd))
    soft_usd = round(hard_usd * float(args.soft_budget_ratio), 4)
    default_cost_ledger = (
        REPO_ROOT / "data" / "derived" / "vertex_cost_ledger.jsonl"
        if args.llm_backend == "vertex"
        else REPO_ROOT / "data" / "derived" / "llm_cost_ledger.jsonl"
    )
    budget = BudgetGuard(
        ledger_path=args.cost_ledger or default_cost_ledger,
        repo_root=REPO_ROOT,
        soft_usd=soft_usd,
        hard_usd=hard_usd,
    )
    board = LiveStatusBoard(
        md_path=REPO_ROOT / "docs" / "m3_live_status.md",
        json_path=REPO_ROOT / "data" / "derived" / "m3_progress.json",
    )

    runner = create_llm_runner(
        backend=args.llm_backend,
        repo_root=REPO_ROOT,
        budget=budget,
        primary_model=args.primary_model,
        fast_model=args.fast_model,
        base_url=args.base_url,
        api_key=args.api_key,
        credentials_path=args.credentials,
        location=args.location,
        timeout_sec=args.timeout_sec,
        max_concurrency=args.max_workers,
        min_max_tokens=args.max_tokens,
        offline_mode=args.offline_mode,
        requests_jsonl_path=args.offline_requests,
        responses_jsonl_path=args.offline_responses,
        dry_run=args.dry_run,
    )

    if args.dry_run:
        s1_est = run_stage1(
            repo_root=REPO_ROOT,
            runner=runner,
            budget=budget,
            board=board,
            dry_run=True,
            index_path=args.index_p1,
            enrich_path=args.enrichments,
            ledger_path=args.ledger,
        )
        s2_est = run_stage2(
            repo_root=REPO_ROOT,
            runner=runner,
            budget=budget,
            board=board,
            dry_run=True,
            index_path=args.index_p1,
            ledger_path=args.ledger,
            enrich_path=args.enrichments,
            hipporag_out_dir=args.hipporag_out_dir,
        )
        print(
            json.dumps(
                {"dry_run": True, "stage1": s1_est, "stage2": s2_est},
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    p0 = (
        {"status": "SKIPPED_BY_FLAG"}
        if args.skip_phase0
        else run_phase0_sync(repo_root=REPO_ROOT)
    )

    s1 = run_stage1(
        repo_root=REPO_ROOT,
        runner=runner,
        budget=budget,
        board=board,
        max_workers=args.max_workers,
        index_path=args.index_p1,
        enrich_path=args.enrichments,
        ledger_path=args.ledger,
    )

    if budget.can_spend_more():
        s2 = run_stage2(
            repo_root=REPO_ROOT,
            runner=runner,
            budget=budget,
            board=board,
            max_workers=args.max_workers,
            index_path=args.index_p1,
            ledger_path=args.ledger,
            enrich_path=args.enrichments,
            hipporag_out_dir=args.hipporag_out_dir,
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

    if args.skip_stage4:
        s4 = {"status": "SKIPPED_BY_FLAG"}
    else:
        s4 = run_stage4(
            repo_root=REPO_ROOT,
            budget=budget,
            board=board,
            stage3_result=s3,
        )

    summary = {
        "phase0": p0,
        "llm_backend": runner.backend_name,
        "primary_model": runner.primary_model,
        "fast_model_resolved": runner.fast_model,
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
