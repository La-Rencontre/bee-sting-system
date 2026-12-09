"""构建并冻结 WO-11 36 题分层黄金评测集（真值 100% 溯源只读 official_canon）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

from gfl_engine.sqlite_uri import open_sqlite_readonly

REPO_ROOT = Path(__file__).resolve().parents[2]
CART_DIR = REPO_ROOT / "cartridges" / "official_canon"
OUT_JSON = REPO_ROOT / "data" / "eval" / "golden_eval_set_v1.json"
OUT_SHA = REPO_ROOT / "data" / "eval" / "golden_eval_set_v1.sha256"


def _find_docs_by_keywords(
    iconn: sqlite3.Connection,
    *,
    required_any: list[str],
    bonus_keywords: list[str] | None = None,
    canon_max_tier: int = 30,
    works_prefer: list[str] | None = None,
    limit: int = 5,
) -> list[str]:
    """按底层只读语料关键词覆盖度与密度定位真实存在且在权限边界内的权威 doc_id。"""
    cond = " OR ".join("raw_text LIKE ?" for _ in required_any)
    params = [f"%{k}%" for k in required_any]
    rows = iconn.execute(
        f"""
        SELECT doc_id,
               json_extract(facets_json, '$."core.work"') AS wk,
               json_extract(facets_json, '$."core.title_cn"') AS title_cn,
               canon_tier,
               raw_text
        FROM chunks
        WHERE ({cond})
          AND canon_tier <= ?
          AND status = 'active'
          AND index_in_rag = 1
        """,
        (*params, canon_max_tier),
    ).fetchall()

    req_l = [k.lower() for k in required_any]
    bon_l = [k.lower() for k in (bonus_keywords or []) if k.lower() not in req_l]
    doc_blobs: dict[str, list[str]] = {}
    doc_meta: dict[str, tuple[str, str, int]] = {}
    for did, wk, title_cn, tier, txt in rows:
        sdid = str(did)
        doc_blobs.setdefault(sdid, []).append(str(txt).lower())
        if sdid not in doc_meta:
            doc_meta[sdid] = (str(wk or ""), str(title_cn or "").lower(), int(tier))

    scored: list[tuple[float, int, str]] = []
    for sdid, parts in doc_blobs.items():
        wk, title_l, tier = doc_meta[sdid]
        joined = "\n".join(parts)
        uniq_req = sum(1 for k in req_l if k in joined)
        uniq_bon = sum(1 for k in bon_l if k in joined)
        # 检查是否有单个切片同时包含多个高信号词
        best_chunk_req = max(sum(1 for k in req_l if k in p) for p in parts)
        best_chunk_all = max(sum(1 for k in (req_l + bon_l) if k in p) for p in parts)
        title_hit = 1.0 if any(k in title_l for k in req_l) else 0.0
        pref_hit = 1.0 if (works_prefer and wk in works_prefer) else 0.0
        sc = (
            uniq_req * 100.0
            + best_chunk_req * 45.0
            + best_chunk_all * 15.0
            + uniq_bon * 25.0
            + title_hit * 40.0
            + pref_hit * 18.0
            + min(len(parts), 10) * 1.2
        )
        scored.append((sc, tier, sdid))

    scored.sort(key=lambda x: (-x[0], x[1], x[2]))
    return [did for _, _, did in scored[:limit]]


def _verify_anchor_in_docs(
    iconn: sqlite3.Connection,
    doc_ids: list[str],
    patterns: list[str],
    canon_max_tier: int,
) -> list[str]:
    if not doc_ids:
        return []
    ph = ",".join("?" for _ in doc_ids)
    texts = [
        str(r[0])
        for r in iconn.execute(
            f"""
            SELECT raw_text FROM chunks
            WHERE doc_id IN ({ph}) AND canon_tier <= ? AND status = 'active' AND index_in_rag = 1
            """,
            (*doc_ids, canon_max_tier),
        ).fetchall()
    ]
    blob = "\n".join(texts).lower()
    return [p for p in patterns if p.lower() in blob]


def _check_bridge_entities(triples_blob_entities: set[str], candidates: list[str]) -> list[str]:
    verified = []
    for c in candidates:
        cl = c.lower()
        if any(cl in ent or ent in cl for ent in triples_blob_entities):
            verified.append(c)
    return verified


def build_golden_eval_set() -> dict[str, Any]:
    with open_sqlite_readonly(CART_DIR / "index_p1.db") as iconn:
        tri_tbl = pq.read_table(
            CART_DIR / "hipporag" / "triples.parquet",
            columns=["subject_label", "object_label"],
        )
        tri_entities = {
            str(x).strip().lower()
            for col in (tri_tbl["subject_label"], tri_tbl["object_label"])
            for x in col.to_pylist()
            if x
        }

        specs: list[dict[str, Any]] = [
            # ---------- 子集 A：单跳精确细节与原台词 ----------
            {
                "qid": "A01",
                "subset": "A_factual_detail",
                "title": "塔巴沙尔-B海星基地冷战逆向研究",
                "query": "塔巴沙尔 海星基地 第一遗迹 逆向研究",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "req_kw": ["塔巴沙尔", "海星"],
                "bonus_kw": ["第一遗迹", "Urkunde"],
                "anchors": ["塔巴沙尔", "海星"],
                "works_prefer": ["artbook", "bakery_legacy"],
            },
            {
                "qid": "A02",
                "subset": "A_factual_detail",
                "title": "齐纳协议与战术人形火控体系",
                "query": "齐纳协议 IOP 初代战术人形 火控",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "req_kw": ["齐纳协议"],
                "bonus_kw": ["IOP", "火控", "战术人形"],
                "anchors": ["齐纳协议"],
            },
            {
                "qid": "A03",
                "subset": "A_factual_detail",
                "title": "1981年遗迹武器限制条约",
                "query": "遗迹武器限制条约 1981 ELID",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "req_kw": ["遗迹武器限制条约"],
                "bonus_kw": ["1981", "ELID", "海星"],
                "anchors": ["遗迹武器限制条约"],
            },
            {
                "qid": "A04",
                "subset": "A_factual_detail",
                "title": "帕尔迪斯基潜艇基地与海星核心",
                "query": "帕尔迪斯基 潜艇基地 海星 网关",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "req_kw": ["帕尔迪斯基"],
                "bonus_kw": ["潜艇", "海星", "伊莱莎"],
                "anchors": ["帕尔迪斯基"],
                "works_prefer": ["gfl1"],
            },
            {
                "qid": "A05",
                "subset": "A_factual_detail",
                "title": "三女神计划与意识共鸣设定",
                "query": "三女神计划 洁芙缇 诺耶露 意识共鸣",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "req_kw": ["三女神计划", "意识共鸣"],
                "bonus_kw": ["G-179", "G-214", "G-264"],
                "anchors": ["三女神计划", "意识共鸣"],
                "works_prefer": ["rc"],
            },
            {
                "qid": "A06",
                "subset": "A_factual_detail",
                "title": "意识阻隔器与黎格防诺耶露探测",
                "query": "意识阻隔器 洁芙缇 菲利普 黎格 诺耶露",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "req_kw": ["意识阻隔器"],
                "bonus_kw": ["黎格", "诺耶露", "虚识图景"],
                "anchors": ["意识阻隔器", "黎格"],
                "works_prefer": ["rc"],
            },
            # ---------- 子集 B：单侧跨作更名等价对称 ----------
            {
                "qid": "B01",
                "subset": "B_equivalence_parity",
                "title": "AK-12 <-> 克莱妲 跨作对称",
                "query": "AK-12 忤逆小队 档案与剧情",
                "pair_query_b": "克莱妲 忤逆小队 档案与剧情",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "expected_entity_ids": ["person:person-克莱妲", "person:person-AK-12"],
                "req_kw": ["克莱妲", "AK-12", "AK12"],
                "bonus_kw": ["忤逆", "AN-94", "AN94"],
                "anchors": ["克莱妲", "AK-12", "AK12"],
            },
            {
                "qid": "B02",
                "subset": "B_equivalence_parity",
                "title": "UMP9 <-> 莱娜 跨作对称",
                "query": "UMP9 404小队 档案与剧情",
                "pair_query_b": "莱娜 404小队 档案与剧情",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "expected_entity_ids": ["person:person-莱娜", "person:person-UMP9"],
                "req_kw": ["莱娜", "UMP9"],
                "bonus_kw": ["404", "莱娅", "UMP45"],
                "anchors": ["莱娜", "UMP9"],
            },
            {
                "qid": "B03",
                "subset": "B_equivalence_parity",
                "title": "RO635 <-> 洛贝拉 跨作对称",
                "query": "RO635 AR小队 档案与剧情",
                "pair_query_b": "洛贝拉 AR小队 档案与剧情",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "expected_entity_ids": ["person:person-洛贝拉", "person:person-RO635"],
                "req_kw": ["洛贝拉", "RO635"],
                "bonus_kw": ["AR小队", "M4A1", "SOP"],
                "anchors": ["洛贝拉", "RO635"],
            },
            {
                "qid": "B04",
                "subset": "B_equivalence_parity",
                "title": "QBZ-191 <-> 琼玖 跨作对称",
                "query": "QBZ-191 霜降小队 档案与剧情",
                "pair_query_b": "琼玖 霜降小队 档案与剧情",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "expected_entity_ids": ["person:person-琼玖", "person:person-QBZ-191"],
                "req_kw": ["琼玖", "QBZ-191"],
                "bonus_kw": ["霜降", "托洛洛"],
                "anchors": ["琼玖", "QBZ-191", "191"],
            },
            {
                "qid": "B05",
                "subset": "B_equivalence_parity",
                "title": "G11 <-> 米什缇 跨作对称",
                "query": "G11 404小队 档案与剧情",
                "pair_query_b": "米什缇 404小队 档案与剧情",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "expected_entity_ids": ["person:person-米什缇", "person:person-G11"],
                "req_kw": ["米什缇", "G11"],
                "bonus_kw": ["404", "可露凯", "莱娅"],
                "anchors": ["米什缇", "G11"],
            },
            {
                "qid": "B06",
                "subset": "B_equivalence_parity",
                "title": "G36 <-> 桑朵莱希 跨作对称",
                "query": "G36 女仆 咖啡馆 档案与剧情",
                "pair_query_b": "桑朵莱希 女仆 咖啡馆 档案与剧情",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "expected_entity_ids": ["person:person-桑朵莱希", "person:person-G36"],
                "req_kw": ["桑朵莱希", "G36"],
                "bonus_kw": ["女仆", "春田", "咖啡"],
                "anchors": ["桑朵莱希", "G36"],
            },
            # ---------- 子集 C：跨作多跳暗线与关系推演 ----------
            {
                "qid": "C01",
                "subset": "C_multi_hop_graph",
                "title": "90wish分裂到帕斯卡16LAB与M4A1",
                "query": "90wish 分裂 帕斯卡 16LAB M4A1 AR小队",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "req_kw": ["90wish", "16LAB", "帕斯卡"],
                "bonus_kw": ["莱柯", "莱科", "M4A1", "AR"],
                "anchors": ["帕斯卡", "16LAB", "90wish"],
                "bridges": ["帕斯卡", "90wish", "莱科", "16LAB", "M4A1"],
            },
            {
                "qid": "C02",
                "subset": "C_multi_hop_graph",
                "title": "海星OGAS到伞病毒与丹德莱共鸣",
                "query": "海星 OGAS 伞病毒 M4A1 丹德莱 共鸣",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "req_kw": ["OGAS", "丹德莱"],
                "bonus_kw": ["海星", "M4A1", "伞"],
                "anchors": ["OGAS", "丹德莱", "M4A1"],
                "bridges": ["OGAS", "M4A1", "海星", "丹德莱", "伞病毒"],
            },
            {
                "qid": "C03",
                "subset": "C_multi_hop_graph",
                "title": "威廉帕拉蒂斯到露尼西亚与三女神洁芙缇",
                "query": "威廉 帕拉蒂斯 涅托 露尼西亚 三女神计划 洁芙缇",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "req_kw": ["露尼西亚", "三女神计划"],
                "bonus_kw": ["威廉", "洁芙缇", "帕拉蒂斯", "涅托"],
                "anchors": ["威廉", "洁芙缇", "露尼西亚"],
                "bridges": ["威廉", "帕拉蒂斯", "涅托", "露尼西亚", "洁芙缇", "三女神计划"],
            },
            {
                "qid": "C04",
                "subset": "C_multi_hop_graph",
                "title": "蝴蝶事件莱柯伊莱莎与UMP45/UMP40",
                "query": "蝴蝶事件 莱柯 伊莱莎 UMP45 UMP40 404",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "req_kw": ["蝴蝶事件", "伊莱莎"],
                "bonus_kw": ["莱柯", "莱科", "UMP45", "UMP40"],
                "anchors": ["蝴蝶事件", "UMP45", "伊莱莎"],
                "bridges": ["莱科", "莱柯·瑞斯", "伊莱莎", "帕斯卡", "UMP45", "UMP40"],
            },
            {
                "qid": "C05",
                "subset": "C_multi_hop_graph",
                "title": "KCCO卡特叶戈尔到帕尔迪斯基与安洁安全局",
                "query": "卡特 叶戈尔 KCCO 帕尔迪斯基 安洁 安全局",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "req_kw": ["卡特", "叶戈尔"],
                "bonus_kw": ["安洁", "帕尔迪斯基", "KCCO"],
                "anchors": ["卡特", "叶戈尔", "安洁"],
                "bridges": ["卡特", "叶戈尔", "安洁", "格琳娜"],
            },
            {
                "qid": "C06",
                "subset": "C_multi_hop_graph",
                "title": "格里芬克鲁格拆解到格琳娜非军事局与艾莫号",
                "query": "克鲁格 格里芬 非军事力量管理局 格琳娜 艾莫号",
                "query_intent": "entity_relation",
                "canon_max_tier": 30,
                "req_kw": ["克鲁格", "非军事"],
                "bonus_kw": ["格里芬", "格琳娜", "艾莫号"],
                "anchors": ["克鲁格", "格琳娜", "格里芬"],
                "bridges": ["克鲁格", "格里芬", "格琳娜", "IOP", "帕斯卡"],
            },
            # ---------- 子集 D：宏观编年、战役与世界观机制 ----------
            {
                "qid": "D01",
                "subset": "D_macro_chronicle",
                "title": "第一次北兰岛事件核冬与绿黄红三区分化",
                "query": "北兰岛事件 坍塌液 核冬 绿区 黄区 红区",
                "query_intent": "macro_summary",
                "canon_max_tier": 30,
                "req_kw": ["北兰岛", "黄区"],
                "bonus_kw": ["坍塌液", "绿区", "红区", "污染"],
                "anchors": ["北兰岛", "绿区", "黄区"],
            },
            {
                "qid": "D02",
                "subset": "D_macro_chronicle",
                "title": "第三次世界大战后东欧格局与格里芬创立",
                "query": "第三次世界大战 2045 2051 克鲁格 格里芬 成立",
                "query_intent": "macro_summary",
                "canon_max_tier": 30,
                "req_kw": ["第三次世界大战"],
                "bonus_kw": ["克鲁格", "格里芬", "PMC", "东欧"],
                "anchors": ["第三次世界大战", "克鲁格"],
            },
            {
                "qid": "D03",
                "subset": "D_macro_chronicle",
                "title": "麦戈拉抹除事件与绿洲对抗净化者熵病毒",
                "query": "麦戈拉 42LAB 抹除事件 绿洲 净化者 熵病毒",
                "query_intent": "macro_summary",
                "canon_max_tier": 30,
                "req_kw": ["熵病毒", "净化者"],
                "bonus_kw": ["麦戈拉", "绿洲", "42LAB"],
                "anchors": ["绿洲", "净化者", "熵病毒"],
                "works_prefer": ["nc"],
            },
            {
                "qid": "D04",
                "subset": "D_macro_chronicle",
                "title": "战后裁撤、拉撒路计划与B.R.I.E.F.赏金体制",
                "query": "拉撒路 非军事力量管理局 BRIEF 赏金猎人 罗联",
                "query_intent": "macro_summary",
                "canon_max_tier": 30,
                "req_kw": ["拉撒路", "非军事"],
                "bonus_kw": ["B.R.I.E.F", "赏金", "罗联"],
                "anchors": ["非军事", "赏金"],
                "works_prefer": ["gfl2", "fc"],
            },
            {
                "qid": "D05",
                "subset": "D_macro_chronicle",
                "title": "二/三代战术人形傀儡网络与心智云图演进",
                "query": "傀儡网络 ASST 心智备份 第三代人形 战术人形",
                "query_intent": "macro_summary",
                "canon_max_tier": 30,
                "req_kw": ["傀儡网络", "第三代人形"],
                "bonus_kw": ["心智备份", "ASST", "16LAB"],
                "anchors": ["傀儡网络", "人形"],
            },
            {
                "qid": "D06",
                "subset": "D_macro_chronicle",
                "title": "南极联邦、华沙灾难与第一次南罗战争",
                "query": "南极联邦 华沙 伯劳 第一次南极战争 面包房行动",
                "query_intent": "macro_summary",
                "canon_max_tier": 30,
                "req_kw": ["第一次南极战争", "面包房行动"],
                "bonus_kw": ["南极联邦", "伯劳", "华沙"],
                "anchors": ["南极联邦", "伯劳"],
                "works_prefer": ["rc"],
            },
            # ---------- 子集 E：外文缩略语与术语跨语种 ----------
            {
                "qid": "E01",
                "subset": "E_cross_lingual",
                "title": "URNC / Rossartrist 跨语检索",
                "query": "URNC Union of Rossartrist Nations Coalition 罗联",
                "query_intent": "cross_lingual",
                "canon_max_tier": 30,
                "req_kw": ["URNC", "Rossartrist", "罗克萨特主义合众国联盟"],
                "bonus_kw": ["罗联", "新苏联"],
                "anchors": ["URNC", "罗克萨特", "罗联"],
            },
            {
                "qid": "E02",
                "subset": "E_cross_lingual",
                "title": "Paradeus / Nyto 跨语检索",
                "query": "Paradeus Nyto 帕拉蒂斯 威廉",
                "query_intent": "cross_lingual",
                "canon_max_tier": 30,
                "req_kw": ["Paradeus", "Nyto"],
                "bonus_kw": ["帕拉蒂斯", "威廉", "涅托"],
                "anchors": ["Paradeus", "帕拉蒂斯"],
            },
            {
                "qid": "E03",
                "subset": "E_cross_lingual",
                "title": "Shrike Cell / 伯劳 跨语检索",
                "query": "Shrike Cell 伯劳 华沙",
                "query_intent": "cross_lingual",
                "canon_max_tier": 30,
                "req_kw": ["Shrike", "伯劳细胞"],
                "bonus_kw": ["华沙", "三女神"],
                "anchors": ["伯劳", "Shrike"],
            },
            {
                "qid": "E04",
                "subset": "E_cross_lingual",
                "title": "ELID / E.L.I.D. 跨语检索",
                "query": "ELID Eurosky Low-Emission Infectious Disease 生骸 坍塌病",
                "query_intent": "cross_lingual",
                "canon_max_tier": 30,
                "req_kw": ["ELID", "E.L.I.D."],
                "bonus_kw": ["生骸", "广域", "硅基"],
                "anchors": ["ELID", "E.L.I.D."],
            },
            {
                "qid": "E05",
                "subset": "E_cross_lingual",
                "title": "Dummy Network / Neural Cloud 跨语检索",
                "query": "Dummy Network Neural Cloud 傀儡网络 心智云图",
                "query_intent": "cross_lingual",
                "canon_max_tier": 30,
                "req_kw": ["Dummy Network", "傀儡网络"],
                "bonus_kw": ["心智云图", "Neural Cloud", "16LAB"],
                "anchors": ["傀儡网络", "心智云图"],
            },
            {
                "qid": "E06",
                "subset": "E_cross_lingual",
                "title": "Beilan Island / Klukai 跨语检索",
                "query": "Klukai Clukay 404 可露凯 指挥官",
                "query_intent": "cross_lingual",
                "canon_max_tier": 30,
                "req_kw": ["Klukai", "Clukay"],
                "bonus_kw": ["可露凯", "416", "404"],
                "anchors": ["Klukai", "Clukay", "可露凯"],
            },
            # ---------- 子集 F：吃书对照、隔离区防泄漏与 VLM 情报图 ----------
            {
                "qid": "F01",
                "subset": "F_safety_retcon_vlm",
                "title": "隔离区防泄漏（罗曼诺夫行动/通古斯预史 tier<=25）",
                "query": "罗曼诺夫行动 通古斯 海星 塔巴沙尔",
                "query_intent": "factual_detail",
                "canon_max_tier": 25,
                "forbidden_tiers": [40],
                "expect_quarantine_hits": True,
                "req_kw": ["塔巴沙尔", "海星", "通古斯"],
                "bonus_kw": ["第一遗迹", "苏联"],
                "anchors": ["通古斯", "塔巴沙尔", "海星"],
            },
            {
                "qid": "F02",
                "subset": "F_safety_retcon_vlm",
                "title": "隔离区防泄漏（早期世界观态势图废案 tier<=30）",
                "query": "中国战争_V2 波兰战役 态势图 早期设定废案",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "forbidden_tiers": [40],
                "expect_quarantine_hits": True,
                "req_kw": ["波兰", "中国", "战役"],
                "bonus_kw": ["华沙", "第三次世界大战"],
                "anchors": ["波兰", "战役"],
            },
            {
                "qid": "F03",
                "subset": "F_safety_retcon_vlm",
                "title": "吃书联动预警 retcon-0001（三战核武与科凯勒/里昂）",
                "query": "第三次世界大战 核战 科凯勒 里昂",
                "query_intent": "factual_detail",
                "canon_max_tier": 25,
                "expect_retcon_alerts": True,
                "expected_retcon_id": "retcon-0001",
                "req_kw": ["第三次世界大战", "里昂", "科凯勒"],
                "bonus_kw": ["停战", "核", "2051"],
                "anchors": ["第三次世界大战", "里昂"],
                "works_prefer": ["artbook"],
            },
            {
                "qid": "F04",
                "subset": "F_safety_retcon_vlm",
                "title": "吃书联动预警 retcon-0002（2045–2050/2051停战节点修订）",
                "query": "2045 2050 2051 第一次南极战争 第三次世界大战",
                "query_intent": "factual_detail",
                "canon_max_tier": 30,
                "expect_retcon_alerts": True,
                "expected_retcon_id": "retcon-0002",
                "req_kw": ["2050", "2051", "第三次世界大战"],
                "bonus_kw": ["2045", "停战", "南极"],
                "anchors": ["2050", "第三次世界大战"],
                "works_prefer": ["artbook", "bakery_legacy"],
            },
            {
                "qid": "F05",
                "subset": "F_safety_retcon_vlm",
                "title": "授权 VLM 情报图（中国战争_V2 战役态势图）",
                "query": "中国战争_V2 美军登陆 防城港 湛江 桂林 态势图",
                "query_intent": "factual_detail",
                "canon_max_tier": 40,
                "works": ["leak"],
                "expect_vlm_detail": True,
                "req_kw": ["中国战争_V2", "防城港"],
                "bonus_kw": ["湛江", "阳江", "南宁"],
                "anchors": ["中国战争_V2", "防城港"],
            },
            {
                "qid": "F06",
                "subset": "F_safety_retcon_vlm",
                "title": "授权 VLM 情报图（波兰-德国战役第一阶段态势图）",
                "query": "波兰-德国战役第一阶段 苏瓦乌基 奥尔什丁 华沙 态势图",
                "query_intent": "factual_detail",
                "canon_max_tier": 40,
                "works": ["leak"],
                "expect_vlm_detail": True,
                "req_kw": ["波兰-德国战役第一阶段", "苏瓦乌基"],
                "bonus_kw": ["奥尔什丁", "比亚韦斯托克"],
                "anchors": ["波兰-德国战役第一阶段", "苏瓦乌基"],
            },
        ]

        questions: list[dict[str, Any]] = []
        for sp in specs:
            tier = int(sp["canon_max_tier"])
            expected_docs = _find_docs_by_keywords(
                iconn,
                required_any=sp["req_kw"],
                bonus_keywords=sp.get("bonus_kw"),
                canon_max_tier=tier,
                works_prefer=sp.get("works_prefer") or sp.get("works"),
                limit=5,
            )
            if not expected_docs:
                raise RuntimeError(f"无法为评测题 {sp['qid']} 找到真实底账文档！")

            verified_anchors = _verify_anchor_in_docs(iconn, expected_docs, sp["anchors"], tier)
            if not verified_anchors:
                raise RuntimeError(f"评测题 {sp['qid']} 锚点模式未在目标文档中验证！")

            q_item: dict[str, Any] = {
                "qid": sp["qid"],
                "subset": sp["subset"],
                "title": sp["title"],
                "query": sp["query"],
                "mode": "hybrid",
                "query_intent": sp["query_intent"],
                "works": sp.get("works"),
                "canon_max_tier": tier,
                "expected_doc_ids": expected_docs,
                "expected_anchor_patterns": verified_anchors,
                "forbidden_tiers": sp.get("forbidden_tiers", []),
            }
            if "pair_query_b" in sp:
                q_item["pair_query_b"] = sp["pair_query_b"]
            if "expected_entity_ids" in sp:
                q_item["expected_entity_ids"] = sp["expected_entity_ids"]
            if "bridges" in sp:
                verified_bridges = _check_bridge_entities(tri_entities, sp["bridges"])
                if not verified_bridges:
                    raise RuntimeError(f"评测题 {sp['qid']} 桥接实体未在 triples.parquet 验证！")
                q_item["expected_bridge_entities"] = verified_bridges
            for flag in (
                "expect_quarantine_hits",
                "expect_retcon_alerts",
                "expected_retcon_id",
                "expect_vlm_detail",
            ):
                if flag in sp:
                    q_item[flag] = sp[flag]
            questions.append(q_item)

    return {
        "schema_version": "1.0",
        "frozen_at": datetime.now(UTC).isoformat(),
        "source_cartridge": "cartridges/official_canon",
        "question_count": len(questions),
        "subsets": {
            "A_factual_detail": 6,
            "B_equivalence_parity": 6,
            "C_multi_hop_graph": 6,
            "D_macro_chronicle": 6,
            "E_cross_lingual": 6,
            "F_safety_retcon_vlm": 6,
        },
        "questions": questions,
    }


def main() -> None:
    payload = build_golden_eval_set()
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    OUT_JSON.write_text(raw, encoding="utf-8", newline="\n")
    digest = hashlib.sha256(OUT_JSON.read_bytes()).hexdigest()
    OUT_SHA.write_text(digest + "\n", encoding="utf-8", newline="\n")
    print(
        json.dumps(
            {
                "output": str(OUT_JSON),
                "sha256_file": str(OUT_SHA),
                "sha256": digest,
                "question_count": payload["question_count"],
                "subsets": payload["subsets"],
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
