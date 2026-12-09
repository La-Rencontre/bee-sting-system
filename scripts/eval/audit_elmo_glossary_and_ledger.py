"""[WO-10] 艾莫 site/data/ 术语清底审计、只读底账溯源与 gfl_glossary.yaml 提炼。"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import yaml

from gfl_engine.sqlite_uri import open_sqlite_readonly

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CARTRIDGE_DIR = REPO_ROOT / "cartridges" / "official_canon"
DEFAULT_AGENTS_MD = REPO_ROOT / "AGENTS.md"
DEFAULT_GLOSSARY_OUT = REPO_ROOT / "config" / "gfl_glossary.yaml"
DEFAULT_AUDIT_OUT = REPO_ROOT / "data" / "derived" / "wo10_data_grounding_audit.json"

ALREADY_INGESTED_CODEX = {
    "codex_rc.js",
    "g1_client_extras.js",
    "fc_archive.js",
}
SCAN_NAME_TOKENS = (
    "term",
    "gloss",
    "codex",
    "dict",
    "lex",
    "vocab",
    "extra",
    "archive",
    "word",
    "lang",
    "name",
)


def _extract_js_payload(raw: str) -> Any:
    """尝试从 .js / .json / .txt 提取首段 JSON 对象或数组。"""
    stripped = raw.strip()
    if not stripped:
        return None
    if stripped[0] in "{[":
        try:
            return json.loads(stripped)
        except json.JSONDecodeError:
            pass
    # 常见 JS 写法：JSON.parse('...') 或 var/const xxx = {...};
    m_parse = re.search(r"JSON\.parse\(\s*(['\"])(.*?)\1\s*\)", stripped, re.DOTALL)
    if m_parse:
        try:
            inner = bytes(m_parse.group(2), "utf-8").decode("unicode_escape")
            return json.loads(inner)
        except Exception:
            pass
    idx_obj = stripped.find("{")
    idx_arr = stripped.find("[")
    starts = [i for i in (idx_obj, idx_arr) if i != -1]
    if not starts:
        return None
    start = min(starts)
    candidate = stripped[start:].rstrip("; \t\r\n")
    try:
        dec = json.JSONDecoder()
        obj, _ = dec.raw_decode(candidate)
        return obj
    except Exception:
        return None


def _estimate_entries_and_sample(fpath: Path) -> tuple[int, Any, list[str]]:
    raw = fpath.read_text(encoding="utf-8", errors="replace")
    parsed = _extract_js_payload(raw)
    if isinstance(parsed, dict):
        keys = list(parsed.keys())[:10]
        # 若字典的 value 大多为标量/列表，则 len(parsed) 为词条数；否则看主容器
        scalar_vals = sum(1 for v in list(parsed.values())[:20] if isinstance(v, str))
        if scalar_vals >= 10 or len(parsed) > 40:
            est = len(parsed)
            first_k = next(iter(parsed)) if parsed else None
            sample = {first_k: parsed[first_k]} if first_k is not None else {}
        else:
            est = 0
            sample = {}
            for k, v in parsed.items():
                if isinstance(v, list):
                    est += len(v)
                    if not sample and v:
                        sample = {k: v[0]}
                elif isinstance(v, dict):
                    est += len(v)
                    if not sample and v:
                        fk = next(iter(v))
                        sample = {f"{k}.{fk}": v[fk]}
            est = est or len(parsed)
        return est, sample, keys
    if isinstance(parsed, list):
        return len(parsed), (parsed[0] if parsed else None), []
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    return len(lines), (lines[:3] if lines else None), []


def _classify_elmo_file(rel_posix: str, sample: Any, keys: list[str]) -> tuple[str, str]:
    low = rel_posix.lower()
    fname = Path(rel_posix).name.lower()
    sample_str = json.dumps(sample, ensure_ascii=False)[:600] if sample is not None else ""

    if fname in ALREADY_INGESTED_CODEX:
        return (
            "already_ingested_codex",
            f"{fname} 已入库 official_canon/ledger.db，需纳入统一只读术语表。",
        )
    if low.startswith("dict/") or "/dict/" in low:
        # 检查是否为少前专有词典或通用外语字典
        gfl_markers = (
            "格里芬",
            "坍塌",
            "帕拉蒂斯",
            "铁血",
            "人形",
            "罗联",
            "griffin",
            "elid",
            "igas",
        )
        if any(m in sample_str.lower() for m in gfl_markers):
            return ("gfl_domain_glossary", "含少前专有名词对照，具备直接提炼价值。")
        return (
            "general_language_dictionary",
            "通用外语/词根查词典或通用译词辅助文件，非少前专有世界观术语表，严禁混入。",
        )
    if low.startswith("feat/"):
        if "glossary" in low or "term" in low or "codex" in low:
            return ("gfl_domain_glossary", "feat/ 目录下含少前术语/图鉴数据，需进一步检视。")
        return ("ui_or_feature_config", "站点前端特性或界面静态配置，非世界观术语对照表。")
    if low.startswith("fu/"):
        return ("ui_or_feature_config", "fu/ 站点辅助检索或前端索引数据。")
    if any(t in fname for t in ("term", "gloss", "codex")):
        return ("gfl_domain_glossary", "含术语/图鉴特征，应评估其专有名词对照价值。")
    if "voice" in fname or low.startswith(("g1v/", "nc/", "g2v/")):
        return ("already_ingested_codex", "语音/角色附属数据（已由 elmo_extras 提取）。")
    return ("other", "常规前端/索引静态资源。")


def scan_elmo_site_data(elmo_data_dir: Path) -> dict[str, Any]:
    if not elmo_data_dir.exists():
        raise FileNotFoundError(f"ElmoLibrary site/data 目录不存在: {elmo_data_dir}")

    top_dirs: dict[str, int] = {}
    audited_files: list[dict[str, Any]] = []

    for p in sorted(elmo_data_dir.rglob("*")):
        if not p.is_file():
            continue
        rel = p.relative_to(elmo_data_dir).as_posix()
        top = rel.split("/", 1)[0] if "/" in rel else "(root)"
        top_dirs[top] = top_dirs.get(top, 0) + 1

        low = rel.lower()
        fname = p.name.lower()
        in_target_dir = low.startswith(("dict/", "fu/", "feat/"))
        matches_tok = any(tok in fname for tok in SCAN_NAME_TOKENS)
        if in_target_dir or matches_tok:
            est, sample, keys = _estimate_entries_and_sample(p)
            cls_tag, verdict = _classify_elmo_file(rel, sample, keys)
            sample_preview = json.dumps(sample, ensure_ascii=False)[:260]
            audited_files.append(
                {
                    "relative_path": rel,
                    "size_bytes": p.stat().st_size,
                    "estimated_entries": est,
                    "top_keys": keys,
                    "classification": cls_tag,
                    "verdict": verdict,
                    "sample_preview": sample_preview,
                }
            )

    return {
        "elmo_data_dir": str(elmo_data_dir),
        "top_level_file_counts": top_dirs,
        "audited_files_count": len(audited_files),
        "audited_files": audited_files,
        "glossary_sources_stats": {
            "glossary.js_entries": len(
                _extract_js_payload(
                    (elmo_data_dir / "glossary.js").read_text(encoding="utf-8", errors="replace")
                )
                or []
            )
            if (elmo_data_dir / "glossary.js").exists()
            else 0,
            "feat_glossary_json_counts": dict(
                json.loads(
                    (elmo_data_dir / "feat" / "glossary.json").read_text(encoding="utf-8")
                ).get("counts")
                or []
            )
            if (elmo_data_dir / "feat" / "glossary.json").exists()
            else {},
        },
    }


def _clean_text(txt: str) -> str:
    s = re.sub(r"<[^>]+>", " ", txt)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def _split_term_head(head: str) -> tuple[str, list[str]]:
    """从 '中文名（英文/别名）' 或 '中文名 / 别名' 提取规范中文与别名。"""
    s = _clean_text(head)
    aliases: list[str] = []
    m = re.match(r"^(.+?)\s*[（(]([^()（）]{2,48})[）)]$", s)
    if m:
        main = m.group(1).strip()
        extra = m.group(2).strip()
        for part in re.split(r"[/|、,;；]", extra):
            p = part.strip()
            if p and p != main:
                aliases.append(p)
        return main, aliases
    return s, aliases


# 核心少前跨语种标准术语基准（辅以底账 rc:codex / fc:codex / g1_client_extras / artbook 实证补充）
CORE_DOMAIN_GLOSSARY_SEEDS: list[dict[str, Any]] = [
    {
        "term_id": "term:collapse_fluid",
        "canonical_cn": "坍塌液",
        "category": "relic_tech",
        "aliases": ["Collapse Fluid", "塌缩液", "コーラップス液", "붕괴액"],
        "summary_cn": "史前遗迹衍生的亚原子结构失稳高能混沌介质，泄漏后诱发E.L.I.D.与核冬。",
        "sources": ["rc:codex:main", "fc:codex:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:reverse_collapse",
        "canonical_cn": "逆向坍塌",
        "category": "relic_tech",
        "aliases": ["Reverse Collapse", "逆坍塌", "リバース・コラプス", "역붕괴"],
        "summary_cn": "在微观信息模板引导下将坍塌液逆向重组为特定高精密物质乃至生命体的终极技术。",
        "sources": ["rc:codex:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:elid",
        "canonical_cn": "E.L.I.D.",
        "category": "relic_tech",
        "aliases": [
            "ELID",
            "广域广谱坍塌液辐射病",
            "坍塌病",
            "Eurosky Low-Emission Infectious Disease",
        ],
        "summary_cn": "暴露于超阈值坍塌粒子后产生的硅基化病理异变，重度患者演化为生骸与伯介姆。",
        "sources": ["rc:codex:main", "fc:codex:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:relic",
        "canonical_cn": "遗迹",
        "category": "relic_tech",
        "aliases": ["Relic", "史前遗迹", "第一遗迹", "Urkunde 01", "OKB-10"],
        "summary_cn": "通古斯、北豪森等地发掘的史前文明造物与科技源头。",
        "sources": ["artbook:v1:cn", "artbook:v2:cn", "rc:side:rc-secret"],
    },
    {
        "term_id": "term:ogas",
        "canonical_cn": "OGAS",
        "category": "ai_protocol",
        "aliases": ["OGAS协议", "自适应认知架构", "丹德莱", "Dandelion"],
        "summary_cn": (
            "源自苏联塔巴沙尔-B海星基地的遗迹自适应人工智能架构，经伞病毒在M4A1体内共鸣觉醒。"
        ),
        "sources": ["gfl1:main", "artbook:v2:cn"],
    },
    {
        "term_id": "term:parapluie",
        "canonical_cn": "伞病毒",
        "category": "ai_protocol",
        "aliases": ["Parapluie", "伞", "Parapluie Virus"],
        "summary_cn": "蝴蝶事件后在铁血与人形网络传播的变异接入协议，兼具感染控制与OGAS唤醒作用。",
        "sources": ["gfl1:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:urnc",
        "canonical_cn": "罗联",
        "category": "faction",
        "aliases": [
            "URNC",
            "罗克萨特主义合众国联盟",
            "Union of Rossartrist Nations Coalition",
            "Rossartrism",
        ],
        "summary_cn": (
            "战后整合泛欧亚秩序的超级联合体，2066年起逐步吸纳新苏联并推行拉撒路与非军事化改造。"
        ),
        "sources": ["fc:codex:main", "rc:codex:main", "gfl2:main"],
    },
    {
        "term_id": "term:antarctic_union",
        "canonical_cn": "南极联邦",
        "category": "faction",
        "aliases": ["AU", "Antarctic Union", "南联", "TASA"],
        "summary_cn": (
            "2078年依托南极冰下遗迹公开浮现的强权，掌握逆向坍塌闭环并与罗联爆发两次罗南战争。"
        ),
        "sources": ["rc:codex:main", "rc:side:rc-secret", "artbook:v1:cn"],
    },
    {
        "term_id": "term:gk",
        "canonical_cn": "格里芬与克鲁格",
        "category": "faction",
        "aliases": ["G&K", "Griffin & Kryuger", "格里芬", "Griffin"],
        "summary_cn": "2053年克鲁格创立的东欧私人军事承包商，2065年商定拆散原有武装架构。",
        "sources": ["gfl1:main", "fc:codex:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:kcco",
        "canonical_cn": "KCCO",
        "category": "faction",
        "aliases": ["特种作战司令部", "新苏联正规军", "Carter", "Yegor"],
        "summary_cn": (
            "新苏联军方鹰派势力（卡特/叶戈尔），在2064年帕尔迪斯基及柏林线与安全局/格里芬死斗。"
        ),
        "sources": ["gfl1:main", "artbook:v2:cn"],
    },
    {
        "term_id": "term:paradeus",
        "canonical_cn": "帕拉蒂斯",
        "category": "faction",
        "aliases": ["Paradeus", "白教", "威廉", "Nyto", "涅托"],
        "summary_cn": "威廉主导的跨作秘密宗教与基因工程组织，贯穿《少前1》《追放》与基因盒子暗战。",
        "sources": ["gfl1:main", "gfl2:main", "artbook:v3:cn"],
    },
    {
        "term_id": "term:sangvis_ferri",
        "canonical_cn": "铁血工造",
        "category": "faction",
        "aliases": ["Sangvis Ferri", "S.F.", "铁血", "Elisa", "伊莱莎"],
        "summary_cn": (
            "2031年成立的军工巨头，2061年蝴蝶事件后AI主控伊莱莎失控暴走，2067年叛乱彻底平定。"
        ),
        "sources": ["gfl1:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:90wish",
        "canonical_cn": "90wish",
        "category": "faction",
        "aliases": ["90WISH", "九零愿景"],
        "summary_cn": (
            "2049年初现的秘密科研结社（莱柯、帕斯卡、威廉等），其分裂遗产塑造全系列主线。"
        ),
        "sources": ["artbook:v2:cn", "gfl1:main"],
    },
    {
        "term_id": "term:16lab",
        "canonical_cn": "16LAB",
        "category": "faction",
        "aliases": ["16Lab", "十六实验室", "Persica", "帕斯卡"],
        "summary_cn": "帕斯卡于2057年创立的尖端人形/火控实验室，研发傀儡网络、ASST烙印与AR小队。",
        "sources": ["gfl1:main", "fc:codex:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:42lab",
        "canonical_cn": "42LAB",
        "category": "faction",
        "aliases": ["42Lab", "四十二实验室", "Magrasea", "麦戈拉", "心智云图计划"],
        "summary_cn": "主导心智云图与麦戈拉超级云端服务器的科研巨头，2060年发生抹除事件。",
        "sources": ["nc:main", "gfl1:main"],
    },
    {
        "term_id": "term:iop",
        "canonical_cn": "IOP",
        "category": "faction",
        "aliases": ["IOP制造公司", "Important Operation Prototype", "Havier", "哈维尔"],
        "summary_cn": "主流自律与战术人形制造商，格里芬核心素体与齐纳协议、心智备份供应商。",
        "sources": ["gfl1:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:three_goddesses",
        "canonical_cn": "三女神计划",
        "category": "project",
        "aliases": ["Three Goddesses", "GAVIRUL", "露尼西亚", "Lunasia", "Jefuty", "Noylu"],
        "summary_cn": (
            "南极联邦2078年启动的完美免疫遗传胚胎工程（洁芙缇/诺耶露/黎格），承接威廉早期执念。"
        ),
        "sources": ["rc:side:rc-secret", "rc:codex:main", "bakery_legacy"],
    },
    {
        "term_id": "term:shrike",
        "canonical_cn": "伯劳",
        "category": "relic_tech",
        "aliases": ["Shrike", "伯劳细胞", "Shrike Cell", "E.L.I.D.变体"],
        "summary_cn": "导致2088年华沙灾难与《逆向坍塌》时期大规模感染异变的高危生物/遗迹衍生物。",
        "sources": ["rc:codex:main", "rc:main"],
    },
    {
        "term_id": "term:neural_cloud",
        "canonical_cn": "心智云图",
        "category": "ai_protocol",
        "aliases": [
            "Neural Cloud",
            "心智备份",
            "ASST",
            "Dummy Network",
            "傀儡网络",
            "Zener Protocol",
        ],
        "summary_cn": "二代战术人形的神经快照与云端容灾体系，配合傀儡网络与ASST烙印形成战力。",
        "sources": ["gfl1:main", "nc:main", "fc:codex:main"],
    },
    {
        "term_id": "term:beilan_incident",
        "canonical_cn": "北兰岛事件",
        "category": "historical_event",
        "aliases": [
            "Beilan Island Incident",
            "第一次北兰岛事件",
            "2030",
            "First Beilan Island Incident",
        ],
        "summary_cn": (
            "2030年坍塌液灾难性泄漏事件，直接触发全球核冬、E.L.I.D.大流行与三区地理格局。"
        ),
        "sources": ["artbook:v1:cn", "fc:codex:main", "rc:codex:main"],
    },
    {
        "term_id": "term:butterfly_incident",
        "canonical_cn": "蝴蝶事件",
        "category": "historical_event",
        "aliases": ["Butterfly Incident", "2061", "Deep Dive"],
        "summary_cn": "2061年末导致莱柯丧生、UMP40陨落、UMP45逃生及铁血AI彻底失控暴走的转折惨案。",
        "sources": ["gfl1:main", "gfl1:side", "artbook:v1:cn"],
    },
    {
        "term_id": "term:contamination_zones",
        "canonical_cn": "绿区/黄区/红区",
        "category": "geography",
        "aliases": ["Green Zone", "Yellow Zone", "Red Zone", "白区", "净化区", "污染区"],
        "summary_cn": "北兰岛事件后大陆按坍塌污染程度与治理层级划分的三级行政生态地带。",
        "sources": ["fc:codex:main", "gfl2:main", "artbook:v1:cn"],
    },
    {
        "term_id": "term:elmo",
        "canonical_cn": "艾莫号",
        "category": "geography",
        "aliases": ["Elmo", "MBV", "移动基地车", "Mobile Base Vehicle"],
        "summary_cn": "《少前2：追放》时代流亡指挥官驾驶并驻扎的黄区大型重装移动基地车。",
        "sources": ["gfl2:main", "fc:codex:main"],
    },
    {
        "term_id": "term:brief",
        "canonical_cn": "B.R.I.E.F.",
        "category": "faction",
        "aliases": [
            "BRIEF",
            "赏金猎人管理组织",
            "非军事力量管理局",
            "Non-Military Forces Administration",
        ],
        "summary_cn": "战后非军事重组期（2065–2067）催生的赏金委托调度与罗联监管体系。",
        "sources": ["gfl2:main", "fc:codex:main"],
    },
    {
        "term_id": "term:gene_box",
        "canonical_cn": "基因盒子",
        "category": "project",
        "aliases": [
            "Gene Box",
            "生体/帕拉蒂斯残部",
            "吉拉尔集团",
            "奥尔劳格财团",
            "Girard",
            "Orlog",
        ],
        "summary_cn": "《追放》黄区时期各方围绕遗留基因密钥与生体实验容器展开的暗战核心线索。",
        "sources": ["gfl2:main"],
    },
]


def build_glossary_from_ledger(
    ledger_path: Path,
    elmo_data_dir: Path,
    output_path: Path,
) -> list[dict[str, Any]]:
    terms: list[dict[str, Any]] = []
    seen_norms: set[str] = set()
    by_norm: dict[str, dict[str, Any]] = {}

    def _norm(s: str) -> str:
        return re.sub(r"[\s·・\-_\"'“”‘’]+", "", s).lower()

    for seed in CORE_DOMAIN_GLOSSARY_SEEDS:
        entry = {
            **seed,
            "aliases": list(seed["aliases"]),
            "sources": list(seed["sources"]),
        }
        terms.append(entry)
        by_norm[_norm(entry["canonical_cn"])] = entry
        seen_norms.add(_norm(entry["canonical_cn"]))
        for al in entry["aliases"]:
            seen_norms.add(_norm(al))

    def _merge_aliases(target: dict[str, Any], extra_aliases: list[str], source_tag: str) -> None:
        if source_tag not in target["sources"]:
            target["sources"].append(source_tag)
        existing_norms = {_norm(target["canonical_cn"])} | {_norm(a) for a in target["aliases"]}
        for al in extra_aliases:
            cal = _clean_text(str(al))
            if not cal or len(cal) > 48:
                continue
            nak = _norm(cal)
            if nak and nak not in existing_norms:
                target["aliases"].append(cal)
                existing_norms.add(nak)

    # 0A) ElmoLibrary/site/data/glossary.js（8 条多语种子表）
    gjs_path = elmo_data_dir / "glossary.js"
    if gjs_path.exists():
        gjs_items = _extract_js_payload(gjs_path.read_text(encoding="utf-8", errors="replace"))
        if isinstance(gjs_items, list):
            for item in gjs_items:
                if not isinstance(item, dict):
                    continue
                m = item.get("m") or {}
                cn_list = m.get("cn") or []
                cn_name = _clean_text(str(cn_list[0] if cn_list else item.get("id", "")))
                if not cn_name:
                    continue
                aliases: list[str] = []
                for lang_k in ("cn", "en", "ja", "ko"):
                    for v in m.get(lang_k) or []:
                        sv = _clean_text(str(v))
                        if sv and sv != cn_name:
                            aliases.append(sv)
                d_arr = item.get("d") or []
                cn_desc = _clean_text(str(d_arr[1] if len(d_arr) > 1 else ""))
                nk = _norm(cn_name)
                existing = by_norm.get(nk)
                if existing:
                    _merge_aliases(existing, aliases, f"elmo:glossary.js#{item.get('id', '')}")
                else:
                    entry = {
                        "term_id": f"elmo_gjs:{item.get('id', nk)}",
                        "canonical_cn": cn_name,
                        "category": "elmo_glossary_seed",
                        "aliases": list(dict.fromkeys(aliases))[:8],
                        "summary_cn": cn_desc[:140],
                        "sources": [f"elmo:glossary.js#{item.get('id', '')}"],
                    }
                    terms.append(entry)
                    by_norm[nk] = entry
                    seen_norms.add(nk)

    # 0B) ElmoLibrary feat/glossary.json（986 条多语术语库中的非个人实体术语）
    fg_path = elmo_data_dir / "feat" / "glossary.json"
    if fg_path.exists():
        fg_data = json.loads(fg_path.read_text(encoding="utf-8"))
        for item in fg_data.get("entries") or []:
            if not isinstance(item, dict):
                continue
            cat = str(item.get("cat") or "")
            od = item.get("od") or {}
            ed = item.get("ed") or {}
            pri = item.get("pri") or {}
            cn_name = _clean_text(str(pri.get("cn") or ""))
            if not cn_name or len(cn_name) > 36:
                continue
            # 人物类已有 entities 表承载，此处重点收录势力/组织/地标/技术及带官方释义者
            if cat == "person" and not od.get("cn"):
                continue
            aliases = []
            for lang_k in ("en", "ja", "ko"):
                val = _clean_text(str(pri.get(lang_k) or ""))
                if val and val != cn_name and len(val) <= 44:
                    aliases.append(val)
            for form_arr in (item.get("f") or {}).get("cn") or []:
                if isinstance(form_arr, list) and form_arr:
                    fn = _clean_text(str(form_arr[0]))
                    if fn and fn != cn_name and len(fn) <= 36:
                        aliases.append(fn)
            nk = _norm(cn_name)
            src_tag = f"elmo:feat/glossary.json#{item.get('id', '')}"
            existing = by_norm.get(nk)
            if existing:
                _merge_aliases(existing, aliases, src_tag)
                continue
            if nk in seen_norms:
                continue
            seen_norms.add(nk)
            summary = _clean_text(str(od.get("cn") or ed.get("cn") or ""))[:160]
            if not summary and not aliases:
                continue
            entry = {
                "term_id": f"elmo_fg:{item.get('id', nk)}",
                "canonical_cn": cn_name,
                "category": cat or "lore_term",
                "aliases": list(dict.fromkeys(aliases))[:6],
                "summary_cn": summary,
                "sources": [src_tag],
            }
            terms.append(entry)
            by_norm[nk] = entry

    with open_sqlite_readonly(ledger_path) as lconn:
        # 1) fc:codex:main（火控世界观公开词典，天然含中英双语）
        for rid, txt, tr_raw in lconn.execute(
            """
            SELECT record_id, text_primary, translations_json
            FROM raw_units
            WHERE doc_id = 'fc:codex:main'
            ORDER BY unit_order ASC
            """
        ).fetchall():
            lines = [ln.strip() for ln in str(txt or "").splitlines() if ln.strip()]
            if not lines:
                continue
            cn_name, extra_al = _split_term_head(lines[0])
            if not cn_name or len(cn_name) > 40:
                continue
            en_title = ""
            try:
                tr_obj = json.loads(str(tr_raw or "{}"))
                en_block = str(tr_obj.get("en") or "").strip()
                if en_block:
                    en_title = _clean_text(en_block.splitlines()[0])
            except Exception:
                en_title = ""
            nk = _norm(cn_name)
            if nk in seen_norms:
                # 若已有核心种子，补充其英文名
                for t in terms:
                    if _norm(t["canonical_cn"]) == nk and en_title and en_title not in t["aliases"]:
                        t["aliases"].append(en_title)
                continue
            seen_norms.add(nk)
            aliases = list(
                dict.fromkeys([a for a in ([en_title] + extra_al) if a and a != cn_name])
            )
            summary = _clean_text(" ".join(lines[1:]))[:160]
            terms.append(
                {
                    "term_id": f"fc:{rid}",
                    "canonical_cn": cn_name,
                    "category": "fc_codex",
                    "aliases": aliases,
                    "summary_cn": summary,
                    "sources": ["fc:codex:main"],
                }
            )

        # 2) rc:codex:main（逆向坍塌图鉴词条，含多语/世界观核心概念）
        for rid, txt, tr_raw in lconn.execute(
            """
            SELECT record_id, text_primary, translations_json
            FROM raw_units
            WHERE doc_id = 'rc:codex:main'
            ORDER BY unit_order ASC
            LIMIT 250
            """
        ).fetchall():
            lines = [ln.strip() for ln in str(txt or "").splitlines() if ln.strip()]
            if not lines:
                continue
            head = re.sub(r"^\[[^\]]+\]\s*", "", lines[0]).strip()
            cn_name, extra_al = _split_term_head(head)
            if not cn_name or len(cn_name) > 36:
                continue
            nk = _norm(cn_name)
            if nk in seen_norms:
                continue
            aliases = list(dict.fromkeys(extra_al))
            try:
                tr_obj = json.loads(str(tr_raw or "{}"))
                for lang_k in ("en", "jp", "kr"):
                    val = str(tr_obj.get(lang_k) or "").strip()
                    if val:
                        first_line = _clean_text(val.splitlines()[0])
                        if 2 <= len(first_line) <= 48 and first_line != cn_name:
                            aliases.append(first_line)
            except Exception:
                pass
            seen_norms.add(nk)
            summary = _clean_text(" ".join(lines[1:]))[:160]
            terms.append(
                {
                    "term_id": f"rc:{rid}",
                    "canonical_cn": cn_name,
                    "category": "rc_codex",
                    "aliases": list(dict.fromkeys(aliases))[:6],
                    "summary_cn": summary,
                    "sources": ["rc:codex:main"],
                }
            )

        # 3) gfl1:codex:client_extras（妖精与重装小队多语名，剔除过长专武碎词，控量精选）
        for rid, sec_id, txt, tr_raw in lconn.execute(
            """
            SELECT record_id, section_id, text_primary, translations_json
            FROM raw_units
            WHERE doc_id = 'gfl1:codex:client_extras'
              AND section_id IN (
                  'gfl1:codex:client_extras:fairies',
                  'gfl1:codex:client_extras:squads'
              )
            ORDER BY unit_order ASC
            """
        ).fetchall():
            lines = [ln.strip() for ln in str(txt or "").splitlines() if ln.strip()]
            if not lines:
                continue
            head = re.sub(r"^\[[^\]]+\]\s*", "", lines[0]).strip()
            cn_name, _ = _split_term_head(head)
            if not cn_name or len(cn_name) > 28 or _norm(cn_name) in seen_norms:
                continue
            aliases = []
            try:
                tr_obj = json.loads(str(tr_raw or "{}"))
                names_arr = tr_obj.get("names") or []
                for n in names_arr[1:4]:
                    sn = _clean_text(str(n))
                    if sn and sn != cn_name and len(sn) <= 36:
                        aliases.append(sn)
            except Exception:
                pass
            seen_norms.add(_norm(cn_name))
            cat = "fairy" if sec_id.endswith(":fairies") else "heavy_ordnance"
            terms.append(
                {
                    "term_id": f"g1ce:{rid}",
                    "canonical_cn": cn_name,
                    "category": cat,
                    "aliases": list(dict.fromkeys(aliases))[:4],
                    "summary_cn": _clean_text(" ".join(lines[1:]))[:120],
                    "sources": ["gfl1:codex:client_extras"],
                }
            )

    doc_yaml = {
        "schema_version": "1.0",
        "read_only": True,
        "generated_by": "scripts/eval/audit_elmo_glossary_and_ledger.py",
        "sources_summary": [
            "ElmoLibrary/site/data/feat/glossary.json (986 entries)",
            "ElmoLibrary/site/data/glossary.js (8 core multilingual GFL seeds)",
            "official_canon/ledger.db (fc/rc codex, client_extras, artbook)",
            "Excluded: ElmoLibrary/site/data/dict/* & dict_*.js",
        ],
        "term_count": len(terms),
        "terms": terms,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(
        yaml.safe_dump(doc_yaml, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    return terms


def audit_ledger_and_agents_truth(
    cartridge_dir: Path,
    agents_md_path: Path,
) -> dict[str, Any]:
    ledger_path = cartridge_dir / "ledger.db"
    index_path = cartridge_dir / "index_p1.db"
    triples_path = cartridge_dir / "hipporag" / "triples.parquet"
    agents_text = agents_md_path.read_text(encoding="utf-8") if agents_md_path.exists() else ""

    with open_sqlite_readonly(ledger_path) as lconn, open_sqlite_readonly(index_path) as iconn:
        # 1) 休谟家族实证核验
        hume_entities = [
            {
                "entity_id": str(r[0]),
                "category": str(r[1]),
                "canonical_name_cn": str(r[2]),
                "merged_into": r[3],
                "names_json": r[4],
            }
            for r in lconn.execute(
                """
                SELECT DISTINCT e.entity_id, e.category, e.canonical_name_cn,
                       e.merged_into_entity_id, e.names_json
                FROM entities e
                LEFT JOIN entity_aliases al ON e.entity_id = al.entity_id
                WHERE e.canonical_name_cn LIKE '%休谟%'
                   OR LOWER(al.alias_text) LIKE '%hume%'
                   OR LOWER(al.alias_text) LIKE '%休谟%'
                """
            ).fetchall()
        ]
        hume_unit_samples: dict[str, list[dict[str, str]]] = {}
        for kw in ("亚瑟·休谟", "路易•休谟", "路易·休谟", "Arthur", "Louis"):
            rows = lconn.execute(
                """
                SELECT u.record_id, d.work, d.title_cn, u.text_primary
                FROM raw_units u
                JOIN documents d ON u.doc_id = d.doc_id
                WHERE u.text_primary LIKE ?
                  AND (u.text_primary LIKE '%休谟%' OR LOWER(u.text_primary) LIKE '%hume%')
                LIMIT 6
                """,
                (f"%{kw}%",),
            ).fetchall()
            hume_unit_samples[kw] = [
                {
                    "record_id": str(r[0]),
                    "work": str(r[1]),
                    "title_cn": str(r[2]),
                    "snippet": str(r[3])[:160],
                }
                for r in rows
            ]

        # 2) AGENTS.md 板块 D 实体真实性核对
        eid_matches = sorted(
            set(
                re.findall(
                    r"`((?:person|char|doll|organisation|faction|place|technology):[^`]+)`",
                    agents_text,
                )
            )
        )
        agents_entity_checks: list[dict[str, Any]] = []
        discrepancies: list[dict[str, Any]] = []
        for eid in eid_matches:
            row = lconn.execute(
                "SELECT entity_id, category, canonical_name_cn, merged_into_entity_id "
                "FROM entities WHERE entity_id = ?",
                (eid,),
            ).fetchone()
            if not row:
                discrepancies.append({"type": "missing_entity_id", "entity_id": eid})
                continue
            agents_entity_checks.append(
                {
                    "entity_id": str(row[0]),
                    "db_category": str(row[1]),
                    "db_canonical_name_cn": str(row[2]),
                    "merged_into": row[3],
                }
            )
            if eid == "organisation:seed-克鲁格" and row[1] == "organisation":
                discrepancies.append(
                    {
                        "type": "db_category_mislabelled",
                        "entity_id": eid,
                        "db_category": row[1],
                        "expected": "person",
                        "note": ("人类创始领袖克鲁格在底账被误标为 organisation，应在配置覆盖"),
                    }
                )
            if eid == "person:person-路易•休谟" and "亚瑟·休谟" in agents_text:
                discrepancies.append(
                    {
                        "type": "handwritten_alias_conflation",
                        "entity_id": eid,
                        "note": (
                            "AGENTS.md 将 路易•休谟 与 亚瑟·休谟 混写为同一条目，需拆分澄清。"
                        ),
                    }
                )

        # 3) 1,145 篇文档摘要 & 11,730 节摘要真实盘点
        summary_counts = {
            row[0]: {"total": int(row[1]), "non_empty_summary": int(row[2])}
            for row in iconn.execute(
                """
                SELECT node_level,
                       COUNT(*) AS total,
                       SUM(
                           CASE WHEN summary_cn IS NOT NULL AND TRIM(summary_cn) != ''
                           THEN 1 ELSE 0 END
                       )
                FROM book_tree_nodes
                GROUP BY node_level
                """
            ).fetchall()
        }

        # 4) 各作品真实文档数与主要战役核查
        docs_by_work = {
            str(r[0]): int(r[1])
            for r in lconn.execute(
                "SELECT work, COUNT(*) FROM documents GROUP BY work ORDER BY work"
            ).fetchall()
        }
        g1_main_docs = [
            {"doc_id": str(r[0]), "title_cn": str(r[1])}
            for r in lconn.execute(
                "SELECT doc_id, title_cn FROM documents "
                "WHERE work = 'gfl1' AND doc_type = 'script' AND doc_id LIKE 'gfl1:main:%' "
                "ORDER BY doc_id"
            ).fetchall()
        ]
        timeline_count = int(lconn.execute("SELECT COUNT(*) FROM timeline_refs").fetchone()[0])

        # 5) 53 张 VLM 情报图 schema 核查
        vlm_rows = lconn.execute(
            "SELECT asset_id, vlm_caption_json, vlm_summary_cn FROM media_assets"
        ).fetchall()
        vlm_key_freq: dict[str, int] = {}
        vlm_populated = 0
        sample_vlm: dict[str, Any] | None = None
        for a_id, vraw, _vsummary in vlm_rows:
            if vraw:
                vlm_populated += 1
                try:
                    vobj = json.loads(str(vraw))
                    if isinstance(vobj, dict):
                        for k in vobj:
                            vlm_key_freq[k] = vlm_key_freq.get(k, 0) + 1
                        if sample_vlm is None:
                            sample_vlm = {"asset_id": a_id, "keys": sorted(vobj.keys())}
                except json.JSONDecodeError:
                    pass

    triples_count = pq.read_metadata(triples_path).num_rows if triples_path.exists() else 0

    return {
        "hume_audit": {
            "entities": hume_entities,
            "unit_samples": hume_unit_samples,
        },
        "agents_entity_count_checked": len(agents_entity_checks),
        "agents_md_discrepancies": discrepancies,
        "book_tree_summary_counts": summary_counts,
        "docs_by_work": docs_by_work,
        "gfl1_main_docs_count": len(g1_main_docs),
        "gfl1_main_docs_sample": g1_main_docs[:15],
        "timeline_refs_count": timeline_count,
        "triples_parquet_rows": int(triples_count),
        "media_assets_total": len(vlm_rows),
        "media_assets_vlm_populated": vlm_populated,
        "media_assets_vlm_keys": vlm_key_freq,
        "media_assets_sample": sample_vlm,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="WO-10 艾莫术语清底与底账数据溯源审计")
    parser.add_argument(
        "--elmo-data-dir",
        type=Path,
        required=True,
        help="本地只读 ElmoLibrary site/data 目录路径",
    )
    parser.add_argument("--cartridge-dir", type=Path, default=DEFAULT_CARTRIDGE_DIR)
    parser.add_argument("--agents-md", type=Path, default=DEFAULT_AGENTS_MD)
    parser.add_argument("--glossary-out", type=Path, default=DEFAULT_GLOSSARY_OUT)
    parser.add_argument("--audit-out", type=Path, default=DEFAULT_AUDIT_OUT)
    args = parser.parse_args()

    elmo_audit = scan_elmo_site_data(args.elmo_data_dir)
    ledger_audit = audit_ledger_and_agents_truth(args.cartridge_dir, args.agents_md)
    terms = build_glossary_from_ledger(
        args.cartridge_dir / "ledger.db",
        args.elmo_data_dir,
        args.glossary_out,
    )

    full_report = {
        "elmo_site_data_audit": elmo_audit,
        "ledger_and_agents_audit": ledger_audit,
        "glossary_generated": {
            "path": str(args.glossary_out),
            "term_count": len(terms),
        },
    }
    args.audit_out.parent.mkdir(parents=True, exist_ok=True)
    args.audit_out.write_text(
        json.dumps(full_report, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 输出紧凑可读摘要至 stdout
    compact_stdout = {
        "elmo_top_dirs": elmo_audit["top_level_file_counts"],
        "elmo_audited_files": [
            {
                "path": f["relative_path"],
                "bytes": f["size_bytes"],
                "est_entries": f["estimated_entries"],
                "classification": f["classification"],
                "verdict": f["verdict"],
            }
            for f in elmo_audit["audited_files"]
        ],
        "glossary_term_count": len(terms),
        "hume_entities": ledger_audit["hume_audit"]["entities"],
        "hume_unit_samples": {
            k: [x["snippet"][:90] for x in v[:2]]
            for k, v in ledger_audit["hume_audit"]["unit_samples"].items()
        },
        "agents_md_discrepancies": ledger_audit["agents_md_discrepancies"],
        "book_tree_summary_counts": ledger_audit["book_tree_summary_counts"],
        "docs_by_work": ledger_audit["docs_by_work"],
        "triples_parquet_rows": ledger_audit["triples_parquet_rows"],
        "media_assets_total": ledger_audit["media_assets_total"],
        "media_assets_vlm_populated": ledger_audit["media_assets_vlm_populated"],
        "media_assets_vlm_keys": ledger_audit["media_assets_vlm_keys"],
        "glossary_sources_stats": elmo_audit.get("glossary_sources_stats"),
    }
    print(json.dumps(compact_stdout, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
