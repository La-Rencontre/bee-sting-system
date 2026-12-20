"""M3 实时遥测看板 (`docs/m3_live_status.md` / `m3_progress.json`) 与 Vertex 预算硬顶守护。"""

from __future__ import annotations

import json
import os
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


class BudgetHardStopError(RuntimeError):
    """保守实耗触及 $185.00 硬熔断线时抛出，安全停止发起新的 Vertex 请求。"""


def _now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _load_dotenv_pricing(repo_root: Path) -> dict[str, str]:
    env_vals: dict[str, str] = {}
    env_path = repo_root / ".env"
    if env_path.exists():
        for raw in env_path.read_text(encoding="utf-8").splitlines():
            ln = raw.strip()
            if not ln or ln.startswith("#") or "=" not in ln:
                continue
            k, v = ln.split("=", 1)
            env_vals[k.strip()] = v.strip().strip('"').strip("'")
    return env_vals


def resolve_model_pricing_detailed(
    model_id: str, repo_root: Path, *, is_batch: bool = False
) -> tuple[float, float, float]:
    """返回 (in_miss_usd_per_1m, in_hit_usd_per_1m, out_usd_per_1m) 保守单价（优先读 .env）。"""
    env_file = _load_dotenv_pricing(repo_root)

    def _get_float(key: str, default: float) -> float:
        raw = os.environ.get(key) or env_file.get(key)
        if raw:
            try:
                return float(raw)
            except ValueError:
                pass
        return default

    low_m = model_id.lower()
    if "deepseek" in low_m:
        # DeepSeek 非高峰口径：输入未命中 $0.15/1M、缓存命中 $0.003/1M、输出(含思考) $0.60/1M
        in_miss = _get_float("DEEPSEEK_PRICE_IN_MISS_USD", 0.15)
        in_hit = _get_float("DEEPSEEK_PRICE_IN_HIT_USD", 0.003)
        out_p = _get_float("DEEPSEEK_PRICE_OUT_USD", 0.60)
    elif "hydrogen" in low_m:
        in_miss = _get_float("VERTEX_PRICE_FAST_IN_USD", 0.50)
        in_hit = in_miss
        out_p = _get_float("VERTEX_PRICE_FAST_OUT_USD", 3.00)
    elif "flash" in low_m or "lite" in low_m:
        in_miss = _get_float("VERTEX_PRICE_FLASH_IN_USD", 0.30)
        in_hit = in_miss
        out_p = _get_float("VERTEX_PRICE_FLASH_OUT_USD", 2.50)
    else:
        # 主力旗舰 Pro 档保守估值：在线 $2.00 / $12.00 per 1M tokens
        in_miss = _get_float("VERTEX_PRICE_PRO_IN_USD", 2.00)
        in_hit = in_miss
        out_p = _get_float("VERTEX_PRICE_PRO_OUT_USD", 12.00)

    if is_batch:
        return (in_miss * 0.5, in_hit * 0.5, out_p * 0.5)
    return (in_miss, in_hit, out_p)


def resolve_model_pricing(
    model_id: str, repo_root: Path, *, is_batch: bool = False
) -> tuple[float, float]:
    """返回 (input_usd_per_1m, output_usd_per_1m) 保守单价（优先读 .env）。"""
    in_miss, _in_hit, out_p = resolve_model_pricing_detailed(
        model_id, repo_root, is_batch=is_batch
    )
    return (in_miss, out_p)


class BudgetGuard:
    """线程安全的 Vertex AI 保守费用守护（含思考 Token 按输出计费，$160 降级/$185 停机）。"""

    def __init__(
        self,
        *,
        ledger_path: Path,
        repo_root: Path,
        soft_usd: float = 160.0,
        hard_usd: float = 185.0,
    ) -> None:
        self.ledger_path = ledger_path
        self.repo_root = repo_root
        self.soft_usd = soft_usd
        self.hard_usd = hard_usd
        self._lock = threading.Lock()
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)

        self.prompt_tokens = 0
        self.cached_prompt_tokens = 0
        self.candidates_tokens = 0
        self.thinking_tokens = 0
        self.billable_output_tokens = 0
        self.total_tokens = 0
        self.total_cost_usd = 0.0
        self.request_count = 0
        self.soft_downgraded = False
        self.soft_downgrade_reason = ""
        self.hard_stopped = False

        if self.ledger_path.exists():
            for raw in self.ledger_path.read_text(encoding="utf-8").splitlines():
                if not raw.strip():
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                self.prompt_tokens += int(item.get("prompt_tokens", 0))
                self.cached_prompt_tokens += int(item.get("cached_prompt_tokens", 0))
                self.candidates_tokens += int(item.get("candidates_tokens", 0))
                self.thinking_tokens += int(item.get("thinking_tokens", 0))
                self.billable_output_tokens += int(item.get("billable_output_tokens", 0))
                self.total_tokens += int(item.get("total_tokens", 0))
                self.total_cost_usd += float(item.get("cost_usd", 0.0))
                self.request_count += 1
            if self.total_cost_usd >= self.soft_usd:
                self.soft_downgraded = True
                self.soft_downgrade_reason = "restored_from_ledger_above_soft_usd"
            if self.total_cost_usd >= self.hard_usd:
                self.hard_stopped = True

    def can_spend_more(self) -> bool:
        with self._lock:
            return not self.hard_stopped and self.total_cost_usd < self.hard_usd

    def activate_soft_downgrade(self, reason: str) -> None:
        with self._lock:
            if not self.soft_downgraded:
                self.soft_downgraded = True
                self.soft_downgrade_reason = reason

    def record(
        self,
        *,
        stage: str,
        model_id: str,
        batch_id: str,
        prompt_tokens: int,
        candidates_tokens: int,
        total_tokens: int,
        reported_thoughts_tokens: int = 0,
        cached_prompt_tokens: int = 0,
        is_batch: bool = False,
    ) -> dict[str, Any]:
        """按保守口径计费（含缓存命中与思考输出）并追加写入成本账本。"""
        in_miss, in_hit, out_p = resolve_model_pricing_detailed(
            model_id, self.repo_root, is_batch=is_batch
        )
        p_tok = max(0, int(prompt_tokens))
        hit_tok = min(p_tok, max(0, int(cached_prompt_tokens)))
        miss_tok = max(0, p_tok - hit_tok)
        billable_out = max(int(candidates_tokens), int(total_tokens) - p_tok)
        thinking_tok = max(
            int(reported_thoughts_tokens), max(0, billable_out - int(candidates_tokens))
        )
        cost_usd = (miss_tok * in_miss + hit_tok * in_hit + billable_out * out_p) / 1_000_000.0

        entry = {
            "ts": _now_iso(),
            "stage": stage,
            "model_id": model_id,
            "batch_id": batch_id,
            "is_batch": is_batch,
            "prompt_tokens": p_tok,
            "cached_prompt_tokens": hit_tok,
            "miss_prompt_tokens": miss_tok,
            "candidates_tokens": int(candidates_tokens),
            "thinking_tokens": thinking_tok,
            "billable_output_tokens": billable_out,
            "total_tokens": max(int(total_tokens), p_tok + billable_out),
            "in_price_per_1m": in_miss,
            "in_hit_price_per_1m": in_hit,
            "out_price_per_1m": out_p,
            "cost_usd": round(cost_usd, 6),
        }

        with self._lock:
            with self.ledger_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            self.prompt_tokens += entry["prompt_tokens"]
            self.cached_prompt_tokens += entry["cached_prompt_tokens"]
            self.candidates_tokens += entry["candidates_tokens"]
            self.thinking_tokens += entry["thinking_tokens"]
            self.billable_output_tokens += entry["billable_output_tokens"]
            self.total_tokens += entry["total_tokens"]
            self.total_cost_usd += cost_usd
            self.request_count += 1
            if self.total_cost_usd >= self.soft_usd and not self.soft_downgraded:
                self.soft_downgraded = True
                self.soft_downgrade_reason = (
                    f"cumulative_cost_{self.total_cost_usd:.2f}_reached_soft_{self.soft_usd:.2f}"
                )
            if self.total_cost_usd >= self.hard_usd:
                self.hard_stopped = True
        return entry

    def summary(self) -> dict[str, Any]:
        with self._lock:
            return {
                "request_count": self.request_count,
                "prompt_tokens": self.prompt_tokens,
                "cached_prompt_tokens": self.cached_prompt_tokens,
                "candidates_tokens": self.candidates_tokens,
                "thinking_tokens": self.thinking_tokens,
                "billable_output_tokens": self.billable_output_tokens,
                "total_tokens": self.total_tokens,
                "total_cost_usd": round(self.total_cost_usd, 4),
                "soft_usd_limit": self.soft_usd,
                "hard_usd_limit": self.hard_usd,
                "soft_downgraded": self.soft_downgraded,
                "soft_downgrade_reason": self.soft_downgrade_reason,
                "hard_stopped": self.hard_stopped,
            }


class LiveStatusBoard:
    """原子更新 docs/m3_live_status.md 与 data/derived/m3_progress.json 监控看板。"""

    def __init__(self, *, md_path: Path, json_path: Path) -> None:
        self.md_path = md_path
        self.json_path = json_path
        self.md_path.parent.mkdir(parents=True, exist_ok=True)
        self.json_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._stage_start_ts = time.monotonic()

    def reset_timer(self) -> None:
        self._stage_start_ts = time.monotonic()

    def update(
        self,
        *,
        stage: str,
        status: str,
        active_compute: str,
        completed_batches: int,
        total_batches: int,
        budget: BudgetGuard,
        extra: dict[str, Any] | None = None,
        warnings: list[str] | None = None,
    ) -> None:
        with self._lock:
            elapsed_sec = max(1.0, time.monotonic() - self._stage_start_ts)
            if completed_batches > 0 and total_batches > completed_batches:
                rate = completed_batches / elapsed_sec
                eta_min = round((total_batches - completed_batches) / max(rate, 1e-6) / 60.0, 1)
            else:
                eta_min = 0.0

            b_sum = budget.summary()
            payload = {
                "updated_at": _now_iso(),
                "stage": stage,
                "status": status,
                "active_compute": active_compute,
                "completed_batches": completed_batches,
                "total_batches": total_batches,
                "progress_pct": round(100.0 * completed_batches / max(1, total_batches), 2),
                "eta_minutes": eta_min,
                "elapsed_minutes": round(elapsed_sec / 60.0, 1),
                "budget": b_sum,
                "warnings": list(warnings or [])[-20:],
                "extra": extra or {},
            }

            tmp_json = self.json_path.with_suffix(".json.tmp")
            tmp_json.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_json.replace(self.json_path)

            pct = payload["progress_pct"]
            elapsed_m = payload["elapsed_minutes"]
            cost = b_sum["total_cost_usd"]
            soft_lim = b_sum["soft_usd_limit"]
            hard_lim = b_sum["hard_usd_limit"]
            soft_f = b_sum["soft_downgraded"]
            hard_f = b_sum["hard_stopped"]
            lines = [
                "# M3 全云端无人值守编译实时监控看板",
                "",
                f"> **最近更新时间：** `{payload['updated_at']}`  ",
                f"> **当前阶段：** `{stage}` | **状态：** `{status}`  ",
                f"> **当前算力/模型：** `{active_compute}`",
                "",
                "## 一、进度与预算总览",
                "| 指标 | 当前值 |",
                "| :--- | :--- |",
                f"| 批次进度 | `{completed_batches} / {total_batches}` ({pct}%) |",
                f"| 本阶段已耗时 / 预计剩余 | `{elapsed_m} min` / `{eta_min} min` |",
                f"| Vertex 输入 Token | `{b_sum['prompt_tokens']:,}` |",
                f"| Vertex 输出正文 Token (`candidates`) | `{b_sum['candidates_tokens']:,}` |",
                f"| Vertex 隐藏思考 Token (`thinking`) | `{b_sum['thinking_tokens']:,}` |",
                f"| Vertex 计费总输出 (`billable_out`) | `{b_sum['billable_output_tokens']:,}` |",
                (
                    f"| 保守累计费用 vs 预算红线 | **`${cost:.4f}`** "
                    f"(软降级 `${soft_lim:.0f}` / 硬熔断 `${hard_lim:.0f}` / 总红线 `$200`) |"
                ),
                f"| 软降级 / 硬熔断状态 | `soft_downgraded={soft_f}` / `hard_stopped={hard_f}` |",
                "",
            ]
            if b_sum["soft_downgrade_reason"]:
                lines.append(f"- **降级原因：** `{b_sum['soft_downgrade_reason']}`")
            if extra:
                lines.append("")
                lines.append("## 二、阶段附加工况")
                lines.append("```json")
                lines.append(json.dumps(extra, ensure_ascii=False, indent=2))
                lines.append("```")
            if payload["warnings"]:
                lines.append("")
                lines.append("## 三、近期告警（最多 20 条）")
                for w in payload["warnings"]:
                    lines.append(f"- {w}")

            tmp_md = self.md_path.with_suffix(".md.tmp")
            tmp_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
            tmp_md.replace(self.md_path)
