"""[WO-10] 从 wo09_entity_alias_audit.json 与只读 ledger.db 生成等价配置 YAML。"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

import yaml

from gfl_engine.sqlite_uri import open_sqlite_readonly

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_AUDIT = REPO_ROOT / "data" / "derived" / "wo09_entity_alias_audit.json"
DEFAULT_LEDGER = REPO_ROOT / "cartridges" / "official_canon" / "ledger.db"
DEFAULT_OUT = REPO_ROOT / "config" / "entity_equivalences.yaml"

# 补充需确保别名齐全的高价值跨作同体实体（不修改只读官方卡带，仅作配置旁挂）
KNOWN_EXTRA_ALIASES: dict[str, list[str]] = {
    "person:person-莱娜": ["UMP9", "Lenna", "莱娜"],
    "person:person-米什缇": ["G11", "Gr G11", "Mechty", "米什缇"],
    "person:person-洛贝拉": ["RO635", "RO", "Robella", "洛贝拉"],
    "person:person-克莱妲": ["AK-12", "AK12", "Koleda", "克莱妲"],
    "person:person-埃芙": ["AN-94", "AN94", "Alva", "埃芙"],
    "person:person-威玛西娜": ["AK-15", "AK15", "Voymastina", "威玛西娜"],
    "person:person-RPK-16": ["RPK-16", "RPK16", "潘多拉", "Pandora"],
    "person:person-琼玖": ["QBZ-191", "191", "Qiongjiu", "琼玖"],
    "person:person-托洛洛": ["AK-Alfa", "AKAlfa", "AK-阿尔法", "Tololo", "托洛洛"],
    "person:person-黛烟": ["95式", "Type 95", "Type95", "Daiyan", "黛烟"],
    "person:person-绛雨": ["97式", "Type 97", "Type97", "Jiangyu", "绛雨"],
    "person:person-桑朵莱希": ["G36", "Gr G36", "Centaureissi", "桑朵莱希"],
    "person:person-塞布丽娜": ["SPAS-12", "SPAS12", "Sabrina", "塞布丽娜"],
    "person:person-闪电": ["OTs-14", "OTs14", "Groza", "闪电"],
    "person:person-索普": ["M4 SOPMOD II", "SOP-II", "SOP2", "Soppo", "索普"],
    "person:person-AR15": ["ST AR-15", "AR-15", "AR15", "阿斯缇亚", "Asteria"],
    "person:person-杜莎妮": ["KSVK", "Dushevnaya", "dusevnyj", "杜莎妮"],
    "person:person-科谢尼娅": ["斯捷奇金", "Stechkin", "Ksenia", "科谢尼娅"],
    "person:person-奇塔": ["MP7", "Gr MP7", "Cheeta", "奇塔"],
    "person:person-比悠卡": ["G28", "Gr G28", "Belka", "比悠卡"],
    "person:person-UMP40": ["UMP40", "莱妮", "Lainie"],
    "person:person-希丽雅": ["G36c", "Gr G36c", "Cecilia", "希丽雅"],
    "person:person-纳甘": ["M1895", "纳甘左轮", "Nagant", "Nagant Revolver", "纳甘"],
    "person:person-海伦": ["DP-12", "DP12", "Helen", "海伦"],
    "person:person-芙铃": ["G41", "Gr G41", "Fuling", "芙铃"],
    "person:person-芙洛伦": ["PA-15", "PA15", "Florence", "芙洛伦"],
    "person:person-琳德": ["AA-12", "AA12", "Lind", "琳德"],
    "organisation:seed-克鲁格": ["克鲁格", "Kryuger", "Kruger"],
    "person:person-默莉朵": ["默莉朵", "莫莉朵", "Morridow"],
}


def build_equivalences(
    *,
    audit_path: Path = DEFAULT_AUDIT,
    ledger_path: Path = DEFAULT_LEDGER,
    out_path: Path = DEFAULT_OUT,
) -> dict[str, Any]:
    if not audit_path.exists():
        raise FileNotFoundError(f"缺少别名体检报告: {audit_path}")
    audit = json.loads(audit_path.read_text(encoding="utf-8"))

    groups: list[dict[str, Any]] = []
    seen_canonical: set[str] = set()

    with open_sqlite_readonly(ledger_path) as lconn:
        all_db_eids = {
            str(r[0]): str(r[1])
            for r in lconn.execute("SELECT entity_id, canonical_name_cn FROM entities").fetchall()
        }

        for item in audit.get("details") or []:
            status = str(item.get("status") or "")
            if status not in {"overlapping_unmerged_duplicate", "split_unmerged"}:
                continue
            hits_a = item.get("hits_a") or []
            hits_b = item.get("hits_b") or []
            member_ids: list[str] = []
            for h in (*hits_b, *hits_a):
                eid = str(h.get("merged_into_entity_id") or h.get("entity_id") or "").strip()
                raw_eid = str(h.get("entity_id") or "").strip()
                for cand in (eid, raw_eid):
                    if cand and cand in all_db_eids and cand not in member_ids:
                        member_ids.append(cand)
            if len(member_ids) < 2:
                continue

            # 优先以追放后规范人名侧（hits_b）作为规范展示主 ID
            canonical_eid = ""
            canonical_name = ""
            if hits_b:
                canonical_eid = str(
                    hits_b[0].get("merged_into_entity_id") or hits_b[0].get("entity_id")
                )
                canonical_name = all_db_eids.get(
                    canonical_eid, str(hits_b[0].get("canonical_name_cn") or "")
                )
            else:
                canonical_eid = member_ids[0]
                canonical_name = all_db_eids.get(canonical_eid, canonical_eid)

            if canonical_eid in seen_canonical:
                continue
            seen_canonical.add(canonical_eid)
            ordered_members = [canonical_eid] + [m for m in member_ids if m != canonical_eid]
            slug = re.sub(r"[^a-zA-Z0-9_\u4e00-\u9fff]+", "_", canonical_name).strip("_").lower()
            extra = list(
                dict.fromkeys(
                    KNOWN_EXTRA_ALIASES.get(canonical_eid, [])
                    + [all_db_eids[m] for m in ordered_members if m in all_db_eids]
                )
            )
            groups.append(
                {
                    "group_id": f"eq:{slug}",
                    "canonical_entity_id": canonical_eid,
                    "canonical_name_cn": canonical_name,
                    "member_entity_ids": ordered_members,
                    "extra_aliases": extra,
                    "note": f"跨作等价展开：{item.get('pair')}（底账只读并联）",
                }
            )

    # 只读分类纠偏与只读别名增强
    category_overrides = {
        "organisation:seed-克鲁格": "person",
    }
    alias_supplements = {
        "person:person-默莉朵": ["莫莉朵", "Morridow"],
        "person:person-路易•休谟": ["路易·休谟", "Louis Hume"],
    }

    doc = {
        "schema_version": "1.0",
        "read_only_overlay": True,
        "generated_by": "scripts/eval/build_entity_equivalences.py",
        "source_audit": "data/derived/wo09_entity_alias_audit.json",
        "group_count": len(groups),
        "groups": groups,
        "category_overrides": category_overrides,
        "alias_supplements": alias_supplements,
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(yaml.safe_dump(doc, allow_unicode=True, sort_keys=False), encoding="utf-8")
    return {"out": str(out_path), "group_count": len(groups)}


def main() -> None:
    parser = argparse.ArgumentParser(
        description="生成只读分裂实体等价配置 config/entity_equivalences.yaml"
    )
    parser.add_argument("--audit", type=Path, default=DEFAULT_AUDIT)
    parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()
    res = build_equivalences(audit_path=args.audit, ledger_path=args.ledger, out_path=args.out)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
