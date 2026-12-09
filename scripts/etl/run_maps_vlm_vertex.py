"""[WO-05-PhaseB-Hybrid] 轨 2：使用 Vertex AI Gemini 4 解析 53 张泄露情报图。

依赖官方 `google-genai` SDK，直接复用 `gfl_compiler.prompts.vlm_prompts` 定稿提示词，
支持 2 图干跑验货 (`--dry-run-sample`)、逐图断点续传、低安全拦截阈值与 429/503 指数退避重试。
"""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from google import genai
from google.genai import types
from google.oauth2 import service_account

from gfl_compiler.prompts.vlm_prompts import (
    LEAK_MAP_SYSTEM_PROMPT,
    build_leak_map_user_prompt,
    parse_leak_map_json,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _mime_for_ext(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".webp":
        return "image/webp"
    if ext == ".gif":
        return "image/gif"
    return "image/png"


def _build_safety_settings(threshold: types.HarmBlockThreshold) -> list[types.SafetySetting]:
    categories = (
        types.HarmCategory.HARM_CATEGORY_HARASSMENT,
        types.HarmCategory.HARM_CATEGORY_HATE_SPEECH,
        types.HarmCategory.HARM_CATEGORY_SEXUALLY_EXPLICIT,
        types.HarmCategory.HARM_CATEGORY_DANGEROUS_CONTENT,
    )
    return [types.SafetySetting(category=c, threshold=threshold) for c in categories]


def _create_vertex_client(credentials_path: Path | None, location: str) -> genai.Client:
    if credentials_path and credentials_path.exists():
        creds = service_account.Credentials.from_service_account_file(
            str(credentials_path),
            scopes=["https://www.googleapis.com/auth/cloud-platform"],
        )
        project = os.environ.get("GOOGLE_CLOUD_PROJECT") or creds.project_id
        return genai.Client(
            vertexai=True,
            credentials=creds,
            project=project,
            location=location,
        )
    api_key = os.environ.get("VERTEX_API_KEY") or os.environ.get("GEMINI_API_KEY")
    if api_key:
        return genai.Client(vertexai=True, api_key=api_key)
    project = os.environ.get("GOOGLE_CLOUD_PROJECT")
    return genai.Client(vertexai=True, project=project, location=location)


def _select_two_dry_run_items(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """挑选 1 张带配对短注的战役态势图 + 1 张无短注地图/编制图作为 2 图干跑样本。"""
    with_cap = next((x for x in items if x.get("paired_caption")), items[0])
    without_cap = next(
        (x for x in items if not x.get("paired_caption") and x["asset_id"] != with_cap["asset_id"]),
        items[1] if len(items) > 1 else items[0],
    )
    return [with_cap, without_cap]


def _call_vertex_for_image(
    client: genai.Client,
    *,
    model: str,
    img_path: Path,
    item: dict[str, Any],
    warnings_list: list[dict[str, Any]],
    lock: threading.Lock,
) -> tuple[dict[str, Any], dict[str, int]]:
    img_bytes = img_path.read_bytes()
    mime_type = _mime_for_ext(img_path)
    base_prompt = build_leak_map_user_prompt(item)

    safety_threshold = types.HarmBlockThreshold.OFF
    usage_totals = {"prompt_tokens": 0, "candidates_tokens": 0, "total_tokens": 0}
    last_err = ""

    for json_attempt in range(2):
        extra = (
            f"\n上次输出校验失败({last_err})，本次请务必只返回完整合法的 10 键 JSON 对象。"
            if json_attempt
            else ""
        )
        contents = [
            types.Part.from_bytes(data=img_bytes, mime_type=mime_type),
            base_prompt + extra,
        ]
        response = None
        for backoff_attempt in range(4):
            cfg = types.GenerateContentConfig(
                system_instruction=LEAK_MAP_SYSTEM_PROMPT,
                response_mime_type="application/json",
                temperature=0.0,
                safety_settings=_build_safety_settings(safety_threshold),
            )
            try:
                response = client.models.generate_content(
                    model=model,
                    contents=contents,
                    config=cfg,
                )
                break
            except Exception as exc:
                err_str = str(exc)
                if safety_threshold == types.HarmBlockThreshold.OFF and (
                    "HarmBlockThreshold" in err_str
                    or "OFF" in err_str
                    or "INVALID_ARGUMENT" in err_str
                ):
                    safety_threshold = types.HarmBlockThreshold.BLOCK_ONLY_HIGH
                    continue
                if any(
                    code in err_str for code in ("429", "503", "RESOURCE_EXHAUSTED", "UNAVAILABLE")
                ):
                    wait_s = 2.0 * (2**backoff_attempt)
                    time.sleep(wait_s)
                    continue
                raise

        if response is None:
            raise RuntimeError(f"Vertex 调用重试耗尽: {item['filename']}")

        if response.usage_metadata:
            usage_totals["prompt_tokens"] += int(response.usage_metadata.prompt_token_count or 0)
            usage_totals["candidates_tokens"] += int(
                response.usage_metadata.candidates_token_count or 0
            )
            usage_totals["total_tokens"] += int(response.usage_metadata.total_token_count or 0)

        if response.candidates:
            fr = response.candidates[0].finish_reason
            fr_name = getattr(fr, "name", str(fr))
            if fr_name not in {"STOP", "FinishReason.STOP"}:
                with lock:
                    warnings_list.append(
                        {
                            "filename": item["filename"],
                            "asset_id": item["asset_id"],
                            "finish_reason": fr_name,
                        }
                    )

        raw_text = response.text or ""
        try:
            parsed = parse_leak_map_json(raw_text)
            if not str(parsed.get("rag_search_summary_cn") or "").strip():
                raise ValueError("rag_search_summary_cn 为空")
            return parsed, usage_totals
        except Exception as exc:
            last_err = str(exc)

    raise RuntimeError(f"{item['filename']} JSON 解析/校验两次均失败: {last_err}")


def main() -> None:
    """CLI 入口：调用 Vertex AI Gemini 4 解析 53 张情报图或 2 图干跑验货。"""
    parser = argparse.ArgumentParser(description="[WO-05-PhaseB-Hybrid] Vertex AI 情报图解析")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=REPO_ROOT
        / "data"
        / "intermediate"
        / "ocr_pages"
        / "leak_maps"
        / "leak_maps_manifest.json",
    )
    parser.add_argument(
        "--ckpt-dir",
        type=Path,
        default=REPO_ROOT / "data" / "intermediate" / "checkpoints" / "leak_maps",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "data" / "intermediate" / "leak_maps_captions.json",
    )
    parser.add_argument(
        "--credentials",
        type=Path,
        default=Path(os.environ["GOOGLE_APPLICATION_CREDENTIALS"])
        if os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
        else None,
    )
    parser.add_argument(
        "--model",
        type=str,
        default=os.environ.get("VERTEX_VLM_MODEL", "gemini-4-neon"),
    )
    parser.add_argument(
        "--location",
        type=str,
        default=os.environ.get("VERTEX_LOCATION", "global"),
    )
    parser.add_argument("--max-workers", type=int, default=4)
    parser.add_argument(
        "--dry-run-sample",
        action="store_true",
        help="仅跑 2 张典型图验货（1 张战区态势图 + 1 张无短注图）并打印结构化结果与 Token 统计",
    )
    args = parser.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    all_items: list[dict[str, Any]] = manifest["items"]
    lm_dir = args.manifest.parent
    args.ckpt_dir.mkdir(parents=True, exist_ok=True)

    target_items = _select_two_dry_run_items(all_items) if args.dry_run_sample else all_items
    client = _create_vertex_client(args.credentials, args.location)

    lock = threading.Lock()
    warnings_list: list[dict[str, Any]] = []
    results_by_aid: dict[str, dict[str, Any]] = {}
    total_usage = {"prompt_tokens": 0, "candidates_tokens": 0, "total_tokens": 0}

    def process_item(item: dict[str, Any]) -> None:
        aid = item["asset_id"]
        fname = str(item["filename"])
        ckpt_path = args.ckpt_dir / f"{Path(fname).stem}.json"
        if ckpt_path.exists() and ckpt_path.stat().st_size > 0:
            cached = json.loads(ckpt_path.read_text(encoding="utf-8"))
            vlm_obj = cached["vlm_result"]
            usage = cached.get(
                "usage", {"prompt_tokens": 0, "candidates_tokens": 0, "total_tokens": 0}
            )
        else:
            vlm_obj, usage = _call_vertex_for_image(
                client,
                model=args.model,
                img_path=lm_dir / fname,
                item=item,
                warnings_list=warnings_list,
                lock=lock,
            )
            ckpt_path.write_text(
                json.dumps(
                    {
                        "asset_id": aid,
                        "filename": fname,
                        "model": args.model,
                        "usage": usage,
                        "vlm_result": vlm_obj,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
        with lock:
            results_by_aid[aid] = {
                "asset_id": aid,
                "filename": fname,
                "original_name": item["original_name"],
                "relative_path": item["relative_path"],
                "sha256": item["sha256"],
                "paired_caption": item.get("paired_caption"),
                "model_tag": args.model,
                "prompt_version": "wo05_v1",
                "vlm_result": vlm_obj,
            }
            for k in total_usage:
                total_usage[k] += int(usage.get(k, 0))

    workers = 2 if args.dry_run_sample else max(1, args.max_workers)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = [pool.submit(process_item, it) for it in target_items]
        for fut in as_completed(futs):
            fut.result()

    ordered_results = [results_by_aid[it["asset_id"]] for it in target_items]

    if args.dry_run_sample:
        print(
            json.dumps(
                {
                    "mode": "dry_run_sample_2_images",
                    "model": args.model,
                    "location": args.location,
                    "usage": total_usage,
                    "warnings": warnings_list,
                    "samples": ordered_results,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(
            {
                "model_id": args.model,
                "location": args.location,
                "prompt_version": "wo05_v1",
                "total_images": len(ordered_results),
                "usage": total_usage,
                "warnings": warnings_list,
                "items": ordered_results,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    usage_report = args.out.parent / "leak_maps_vertex_usage.json"
    usage_report.write_text(
        json.dumps(
            {
                "model": args.model,
                "location": args.location,
                "total_images": len(ordered_results),
                "usage": total_usage,
                "warnings": warnings_list,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    print(f"[done] 53 张情报图解析已写入 {args.out}，Token 消耗: {total_usage}", flush=True)


if __name__ == "__main__":
    main()
