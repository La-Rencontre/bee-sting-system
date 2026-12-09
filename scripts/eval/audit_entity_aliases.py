"""[WO-09] 只读体检 official_canon/ledger.db 跨作实体与别名断链情况（绝不修改官方卡带）。"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from gfl_engine.sqlite_uri import open_sqlite_readonly

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_LEDGER = REPO_ROOT / "cartridges" / "official_canon" / "ledger.db"
DEFAULT_OUT = REPO_ROOT / "data" / "derived" / "wo09_entity_alias_audit.json"

# 30+ 组高优先级跨作核心人物/阵营对照清单：(旧作/枪械/别名 A, 新作/常用/本名 B, 预期分类)
CROSS_GAME_AUDIT_PAIRS: tuple[tuple[str, str, str], ...] = (
    ("HK416", "可露凯", "character"),
    ("UMP45", "莱娅", "character"),
    ("UMP9", "莱娜", "character"),
    ("G11", "米什缇", "character"),
    ("WA2000", "玛绮朵", "character"),
    ("RO635", "洛贝拉", "character"),
    ("G36", "桑朵莱希", "character"),
    ("AK-12", "克莱妲", "character"),
    ("AN-94", "埃芙", "character"),
    ("AK-15", "威玛西娜", "character"),
    ("RPK-16", "潘多拉", "character"),
    ("QBZ-191", "琼玖", "character"),
    ("AK-Alfa", "托洛洛", "character"),
    ("95式", "黛烟", "character"),
    ("97式", "绛雨", "character"),
    ("SPAS-12", "塞布丽娜", "character"),
    ("OTs-14", "闪电", "character"),
    ("M4 SOPMOD II", "索普", "character"),
    ("ST AR-15", "AR15", "character"),
    ("KSVK", "杜莎妮", "character"),
    ("斯捷奇金", "科谢尼娅", "character"),
    ("MP7", "奇塔", "character"),
    ("G28", "比悠卡", "character"),
    ("UMP40", "莱妮", "character"),
    ("Gr G36c", "希丽雅", "character"),
    ("M1895", "纳甘", "character"),
    ("DP-12", "海伦", "character"),
    ("G41", "芙铃", "character"),
    ("PA-15", "芙洛伦", "character"),
    ("AA-12", "琳德", "character"),
    ("克鲁格", "Kryuger", "person"),
    ("莱柯", "Lycoris", "person"),
    ("叶戈尔", "Yegor", "person"),
    ("莫莉朵", "Morridow", "person"),
    ("格雷", "Gray", "person"),
    ("南极联邦", "Antarctic Union", "faction"),
)


def _lookup_term(conn: Any, term: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT DISTINCT e.entity_id, e.category, e.canonical_name_cn, e.merged_into_entity_id
        FROM entities e
        LEFT JOIN entity_aliases al ON e.entity_id = al.entity_id
        WHERE LOWER(e.canonical_name_cn) = LOWER(?) OR LOWER(al.alias_text) = LOWER(?)
        """,
        (term, term),
    ).fetchall()
    return [
        {
            "entity_id": str(r[0]),
            "category": str(r[1]),
            "canonical_name_cn": str(r[2]),
            "merged_into_entity_id": str(r[3]) if r[3] else None,
        }
        for r in rows
    ]


def audit_aliases(ledger_path: Path = DEFAULT_LEDGER) -> dict[str, Any]:
    results: list[dict[str, Any]] = []
    proposals: list[dict[str, Any]] = []
    counts: dict[str, int] = {
        "unified": 0,
        "overlapping_unmerged_duplicate": 0,
        "split_unmerged": 0,
        "missing_alias": 0,
        "missing_entity": 0,
        "wrong_category": 0,
    }

    with open_sqlite_readonly(ledger_path) as conn:
        for idx, (term_a, term_b, expected_cat) in enumerate(CROSS_GAME_AUDIT_PAIRS, start=1):
            hits_a = _lookup_term(conn, term_a)
            hits_b = _lookup_term(conn, term_b)
            eids_a = {h["merged_into_entity_id"] or h["entity_id"] for h in hits_a}
            eids_b = {h["merged_into_entity_id"] or h["entity_id"] for h in hits_b}
            all_active_eids = eids_a | eids_b

            if not hits_a and not hits_b:
                status = "missing_entity"
                proposals.append(
                    {
                        "op_type": "ADD_ENTITY",
                        "target_store": "ledger.db",
                        "idempotency_key": f"wo09-audit-{idx}-add",
                        "payload": {
                            "entity_id": f"{expected_cat}:seed-{term_a}",
                            "category": expected_cat,
                            "canonical_name_cn": term_a,
                            "names": {"cn": term_a, "en": term_b},
                        },
                        "rationale": f"跨作高频核心实体 {term_a}/{term_b} 尚未收录官方实体表",
                    }
                )
            elif eids_a & eids_b and len(all_active_eids) > 1:
                # 主实体已带别名可互相召回，但底账仍残留未合并旧枪名重复实体
                status = "overlapping_unmerged_duplicate"
                dst = hits_b[0]["merged_into_entity_id"] or hits_b[0]["entity_id"]
                for h in hits_a:
                    src = h["entity_id"]
                    if src != dst and not h["merged_into_entity_id"]:
                        proposals.append(
                            {
                                "op_type": "MERGE_ENTITY",
                                "target_store": "ledger.db",
                                "idempotency_key": f"wo09-audit-{idx}-merge-{src}",
                                "payload": {"source_entity_id": src, "target_entity_id": dst},
                                "rationale": (
                                    f"共享别名但存在未合并实体：{src}({term_a}) -> {dst}({term_b})"
                                ),
                            }
                        )
            elif eids_a & eids_b:
                cats = {h["category"] for h in (*hits_a, *hits_b)}
                if expected_cat == "person" and "organisation" in cats and "person" not in cats:
                    status = "wrong_category"
                else:
                    status = "unified"
            elif hits_a and hits_b:
                status = "split_unmerged"
                # 优先将前作枪名实体重定向至追放规范名实体
                src = hits_a[0]["entity_id"]
                dst = hits_b[0]["entity_id"]
                proposals.append(
                    {
                        "op_type": "MERGE_ENTITY",
                        "target_store": "ledger.db",
                        "idempotency_key": f"wo09-audit-{idx}-merge",
                        "payload": {"source_entity_id": src, "target_entity_id": dst},
                        "rationale": f"将分裂实体 {src}({term_a}) 合并至 {dst}({term_b})",
                    }
                )
            else:
                status = "missing_alias"
                anchor = hits_b[0] if hits_b else hits_a[0]
                missing_txt = term_a if not hits_a else term_b
                proposals.append(
                    {
                        "op_type": "UPDATE_ALIAS",
                        "target_store": "ledger.db",
                        "idempotency_key": f"wo09-audit-{idx}-alias",
                        "payload": {
                            "entity_id": anchor["entity_id"],
                            "alias_text": missing_txt,
                            "lang": "cn"
                            if any("\u4e00" <= ch <= "\u9fff" for ch in missing_txt)
                            else "en",
                        },
                        "rationale": (
                            f"为主实体 {anchor['entity_id']} 补充缺失跨作别名 {missing_txt}"
                        ),
                    }
                )

            counts[status] = counts.get(status, 0) + 1
            results.append(
                {
                    "pair": f"{term_a} <-> {term_b}",
                    "expected_category": expected_cat,
                    "status": status,
                    "hits_a": hits_a,
                    "hits_b": hits_b,
                }
            )

    return {
        "total_pairs": len(CROSS_GAME_AUDIT_PAIRS),
        "summary_counts": counts,
        "candidate_proposals_count": len(proposals),
        "candidate_proposals": proposals,
        "details": results,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="只读体检官方底账跨作实体与别名断链情况")
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    report = audit_aliases(args.ledger)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        json.dumps(
            {
                "out": str(args.out),
                "total_pairs": report["total_pairs"],
                "summary_counts": report["summary_counts"],
                "candidate_proposals_count": report["candidate_proposals_count"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
