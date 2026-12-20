"""路线 A 多空间注册表与统一检索引擎（只读官方卡带 + 可写私有动态空间热覆写与纯文本跨空间融合）。"""

from __future__ import annotations

import json
import os
import re
import threading
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

import jieba
import yaml
from pydantic import BaseModel

from gfl_engine.embedder import EmbedderClient
from gfl_engine.envelope import (
    AdjacentPointer,
    BonusSignals,
    BriefCausalSubgraph,
    BriefLoreEnvelope,
    BriefQuoteItem,
    BriefSectionItem,
    PayloadHit,
    QuarantineSample,
    QuarantineSignal,
    RetconAlert,
    SearchEnvelope,
    compact_bonus_signals,
    estimate_tokens,
    truncate_to_token_budget,
)
from gfl_engine.equivalences import EntityEquivalenceMap
from gfl_engine.glossary import GlossaryIndex
from gfl_engine.inference_config import load_inference_config
from gfl_engine.pillars.pillar2_vector import PillarTwoVectorEngine
from gfl_engine.pillars.pillar3_graph import PillarThreeGraphEngine
from gfl_engine.pillars.script_index import PillarOneEngine
from gfl_engine.reranker import CrossSpaceReranker
from gfl_engine.sqlite_uri import open_sqlite_readonly

ENGINE_VERSION = "0.1.0"
SUPPORTED_SCHEMA_VERSIONS = frozenset({"1.0", "2.0"})
_open_ro = open_sqlite_readonly

_PRIVATE_FTS_STOPWORDS = frozenset(
    {
        "查",
        "一下",
        "查一下",
        "查询",
        "关于",
        "条目",
        "原文",
        "检查",
        "附带",
        "路径",
        "的",
        "了",
        "吗",
        "呢",
        "啊",
        "吧",
        "里",
        "中",
        "内",
        "或",
        "或者",
        "和",
        "与",
        "及",
        "以及",
        "并",
        "并且",
        "请问",
        "帮我",
        "帮忙",
        "调",
        "调出",
        "找",
        "找一下",
        "看看",
        "列出",
        "总结",
        "说明",
        "介绍",
        "是什么",
        "怎么",
        "为什么",
        "哪些",
        "哪里",
        "有没有",
        "是否",
        "这个",
        "那个",
        "这些",
        "那些",
        "相关",
        "内容",
        "资料",
        "信息",
        "记录",
        "里面",
        "其中",
        "对应",
        "具体",
        "详细",
    }
)
_PRIVATE_FTS_STRUCTURAL_WORDS = frozenset(
    {
        "设定",
        "设定集",
        "第一",
        "一章",
        "第一章",
        "第二章",
        "第三章",
        "章节",
        "故事",
        "剧情",
        "档案",
        "扫图",
        "配图",
        "图片",
    }
)
_LEADING_VERB_CHARS = frozenset(
    {
        "见",
        "找",
        "去",
        "到",
        "在",
        "从",
        "被",
        "把",
        "给",
        "向",
        "对",
        "跟",
        "与",
        "和",
        "问",
        "杀",
        "救",
        "抓",
    }
)


def resolve_space_ledger_path(sdir: Path) -> Path:
    """统一解析空间单一权威账本路径：manifest.ledger_db -> ledger.db -> private_ledger.db。"""
    mf = sdir / "manifest.json"
    if mf.exists():
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
            declared = str(data.get("ledger_db") or "").strip()
            if declared:
                cand = sdir / declared
                if cand.exists():
                    return cand
        except (OSError, json.JSONDecodeError):
            pass
    canon = sdir / "ledger.db"
    if canon.exists():
        return canon
    legacy = sdir / "private_ledger.db"
    if legacy.exists():
        return legacy
    return canon


def _parse_ver(v: str) -> tuple[int, ...]:
    nums: list[int] = []
    for part in str(v).strip().split("."):
        m = re.match(r"(\d+)", part)
        nums.append(int(m.group(1)) if m else 0)
    return tuple(nums or [0])


class SpaceConfig(BaseModel):
    """单个知识空间卡带的挂载配置（official_canon 强制只读，私有空间可读写）。"""

    space_id: str
    display_name: str
    path: str
    access_mode: str = "read_only"
    enabled: bool = True
    embedder_profile: str = "static_4b"
    fallback_mode: str = "fts_only"
    default_canon_tier: int = 50


class SpaceRegistry:
    """读取 config/spaces.yaml，校验卡带版本兼容性并提供多空间路由。"""

    def __init__(
        self,
        spaces: dict[str, SpaceConfig],
        *,
        raw_config: dict[str, Any] | None = None,
        repo_root: Path | None = None,
    ) -> None:
        self._spaces = spaces
        self.raw_config = raw_config or {}
        self.repo_root = repo_root

    @classmethod
    def from_yaml(cls, config_path: Path) -> SpaceRegistry:
        """从 spaces.yaml 加载多空间注册表（缺失时回退至同目录 spaces.example.yaml）。"""
        resolved_path = config_path
        if not resolved_path.exists() and resolved_path.name == "spaces.yaml":
            fallback = resolved_path.with_name("spaces.example.yaml")
            if fallback.exists():
                resolved_path = fallback
        data = yaml.safe_load(resolved_path.read_text(encoding="utf-8")) or {}
        raw_spaces: dict[str, Any] = data.get("spaces") or {}
        parsed = {
            sid: SpaceConfig(space_id=sid, **cfg)
            for sid, cfg in raw_spaces.items()
            if isinstance(cfg, dict)
        }
        repo_root = resolved_path.resolve().parent.parent
        return cls(parsed, raw_config=data, repo_root=repo_root)

    def get(self, space_id: str) -> SpaceConfig | None:
        """获取指定空间配置。"""
        return self._spaces.get(space_id)

    def enabled_spaces(self) -> list[SpaceConfig]:
        """列出全部已启用的知识空间。"""
        return [s for s in self._spaces.values() if s.enabled]

    def resolve_space_dir(self, space_id: str, base_root: Path | None = None) -> Path | None:
        """解析空间物理目录并校验 manifest.json 版本兼容。"""
        cfg = self._spaces.get(space_id)
        if cfg is None:
            return None
        root = base_root or self.repo_root or Path.cwd()
        sdir = Path(cfg.path)
        if not sdir.is_absolute():
            sdir = (root / sdir).resolve()
        manifest_path = sdir / "manifest.json"
        if manifest_path.exists():
            mf = json.loads(manifest_path.read_text(encoding="utf-8"))
            schema_v = str(mf.get("schema_version") or "2.0")
            if schema_v not in SUPPORTED_SCHEMA_VERSIONS:
                raise RuntimeError(f"空间 {space_id} 的 schema_version={schema_v} 不受当前引擎支持")
            min_ev = str(mf.get("min_engine_version") or "0.0.0")
            if _parse_ver(min_ev) > _parse_ver(ENGINE_VERSION):
                raise RuntimeError(
                    f"空间 {space_id} 要求引擎版本 >= {min_ev}，当前为 {ENGINE_VERSION}"
                )
        return sdir

    def resolve_effective_pillars(
        self,
        space_id: str,
        *,
        lancedb_available: bool = False,
        hipporag_available: bool = False,
    ) -> list[str]:
        """当向量或图谱制品未就绪时自动优雅降级至支柱一（FTS5 + 目录树）。"""
        cfg = self._spaces.get(space_id)
        pillars = ["script_fts"]
        if cfg is None:
            return pillars
        if lancedb_available:
            pillars.append("lancedb")
        if hipporag_available and cfg.fallback_mode != "fts_only":
            pillars.append("hipporag")
        return pillars


class MultiSpaceEngine:
    """路线 A 多空间协同引擎（官方三支柱、私有热覆写、纯文本精排与 OOP 反射）。"""

    def __init__(
        self,
        *,
        spaces_config_path: Path,
        repo_root: Path | None = None,
        embed_url: str | None = None,
        rerank_url: str | None = None,
        jieba_dict_path: Path | None = None,
        tag_registry_yaml_path: Path | None = None,
        agents_md_path: Path | None = None,
        official_dir_override: Path | None = None,
        official_ledger_override: Path | None = None,
    ) -> None:
        self.repo_root = (repo_root or spaces_config_path.resolve().parent.parent).resolve()
        self.agents_md_path = agents_md_path or (self.repo_root / "AGENTS.md")
        self.registry = SpaceRegistry.from_yaml(spaces_config_path)
        self.jieba_dict_path = jieba_dict_path or (self.repo_root / "config" / "jieba_gfl_dict.txt")

        self.tag_yaml_rules = self._load_yaml_tag_rules(
            tag_registry_yaml_path or (self.repo_root / "config" / "tag_registry.yaml")
        )
        self.inference_config = load_inference_config(self.repo_root)

        # HTTP 推理边车路由：参数 > 环境变量 > inference.local/yaml > spaces.yaml > example
        raw_cfg = self.registry.raw_config
        emb_cfg = (raw_cfg.get("embedders") or {}).get("static_4b") or {}
        rr_cfg = raw_cfg.get("reranker") or {}
        has_user_inf = (
            (self.repo_root / "config" / "inference.local.yaml").is_file()
            or (self.repo_root / "config" / "inference.yaml").is_file()
        )
        has_spaces_emb = isinstance(emb_cfg, dict) and "base_url" in emb_cfg
        has_spaces_rr = isinstance(rr_cfg, dict) and "base_url" in rr_cfg

        if embed_url is not None:
            resolved_emb_url = embed_url
        elif "GFL_EMBED_API_BASE" in os.environ:
            resolved_emb_url = os.environ["GFL_EMBED_API_BASE"]
        elif has_user_inf and self.inference_config.embedder.base_url:
            resolved_emb_url = self.inference_config.embedder.base_url
        elif has_spaces_emb:
            resolved_emb_url = str(emb_cfg.get("base_url") or "")
        else:
            resolved_emb_url = self.inference_config.embedder.base_url

        if rerank_url is not None:
            resolved_rr_url = rerank_url
        elif "GFL_RERANK_API_BASE" in os.environ:
            resolved_rr_url = os.environ["GFL_RERANK_API_BASE"]
        elif has_user_inf and self.inference_config.reranker.base_url:
            resolved_rr_url = self.inference_config.reranker.base_url
        elif has_spaces_rr:
            resolved_rr_url = str(rr_cfg.get("base_url") or "")
        else:
            resolved_rr_url = self.inference_config.reranker.base_url

        emb_timeout = float(
            self.inference_config.embedder.timeout_sec
            if has_user_inf
            else (emb_cfg.get("timeout_sec") or self.inference_config.embedder.timeout_sec)
        )
        rr_timeout = float(
            self.inference_config.reranker.timeout_sec
            if has_user_inf
            else (rr_cfg.get("timeout_sec") or self.inference_config.reranker.timeout_sec)
        )

        self.embedder = EmbedderClient(
            base_url=resolved_emb_url,
            api_key=self.inference_config.embedder.api_key,
            model_id=str(emb_cfg.get("model_id") or self.inference_config.embedder.model_id),
            embed_dim=int(emb_cfg.get("mrl_dim") or self.inference_config.embedder.mrl_dim),
            timeout=emb_timeout,
            connect_timeout=self.inference_config.embedder.connect_timeout_sec,
        )
        rr_proto = self.inference_config.reranker.protocol
        if rr_proto not in {"auto", "rerank", "qwen3_logprob"}:
            rr_proto = "auto"
        self.reranker = CrossSpaceReranker(
            rerank_url=resolved_rr_url,
            api_key=self.inference_config.reranker.api_key,
            model_id=str(rr_cfg.get("primary_model") or self.inference_config.reranker.model_id),
            protocol=rr_proto,  # type: ignore[arg-type]
            timeout=rr_timeout,
            connect_timeout=self.inference_config.reranker.connect_timeout_sec,
            concurrency=self.inference_config.reranker.concurrency or None,
        )

        # 挂载空间句柄与私有空间实例/注册表缓存
        self.official_dir: Path | None = None
        self.p1: PillarOneEngine | None = None
        self.p2: PillarTwoVectorEngine | None = None
        self.p3: PillarThreeGraphEngine | None = None
        self._p2_dep_missing = False
        self.private_spaces: dict[str, Path] = {}
        self.private_p2: dict[str, PillarTwoVectorEngine] = {}
        self._private_p1_cache: dict[str, tuple[tuple[int, int, int, int], PillarOneEngine]] = {}
        self._private_p1_lock = threading.Lock()
        self._merged_tag_reg_cache: tuple[tuple[Any, ...], dict[str, dict[str, Any]]] | None = None
        self._tag_reg_lock = threading.Lock()
        self._private_jieba_loaded = False
        eq_cand = self.repo_root / "config" / "entity_equivalences.yaml"
        gl_cand = self.repo_root / "config" / "gfl_glossary.yaml"
        self.entity_equivalences_path: Path | None = eq_cand if eq_cand.exists() else None
        self.glossary_path: Path | None = gl_cand if gl_cand.exists() else None
        self._shared_equivalences: EntityEquivalenceMap | None = None
        self._shared_glossary: GlossaryIndex | None = None

        for scfg in self.registry.enabled_spaces():
            if (
                official_dir_override is not None
                and (scfg.space_id == "official_canon" or scfg.access_mode == "read_only")
            ):
                sdir = official_dir_override.resolve()
            else:
                sdir = self.registry.resolve_space_dir(scfg.space_id, self.repo_root)
            if sdir is None or not sdir.exists():
                continue
            if scfg.space_id == "official_canon" or scfg.access_mode == "read_only":
                ledger_p = (
                    official_ledger_override.resolve()
                    if official_ledger_override is not None
                    else (sdir / "ledger.db")
                )
                index_p = sdir / "index_p1.db"
                if ledger_p.exists() and index_p.exists():
                    self.official_dir = sdir
                    self.p1 = PillarOneEngine(
                        ledger_db_path=ledger_p,
                        index_p1_db_path=index_p,
                        jieba_dict_path=self.jieba_dict_path,
                        entity_equivalences_path=self.entity_equivalences_path,
                        glossary_path=self.glossary_path,
                    )
                    self._shared_equivalences = self.p1.equivalences
                    self._shared_glossary = self.p1.glossary
                    p2_inst = PillarTwoVectorEngine(
                        lancedb_dir=sdir / "vectors.lance",
                        index_p1_db_path=index_p,
                        ledger_db_path=ledger_p,
                        p1_helper=self.p1,
                    )
                    self._p2_dep_missing = not p2_inst.dependency_available()
                    self.p2 = p2_inst if p2_inst.is_ready() else None
                    p3_inst = PillarThreeGraphEngine(
                        hipporag_dir=sdir / "hipporag",
                        index_p1_db_path=index_p,
                        ledger_db_path=ledger_p,
                        runtime_cache_dir=self.repo_root / "data" / "derived" / "runtime_cache",
                        entity_equivalences_path=self.entity_equivalences_path,
                        glossary_path=self.glossary_path,
                        p1_helper=self.p1,
                    )
                    self.p3 = p3_inst if p3_inst.is_ready() else None
            else:
                if (resolve_space_ledger_path(sdir)).exists() and (sdir / "index_p1.db").exists():
                    self.private_spaces[scfg.space_id] = sdir
                    self.private_p2[scfg.space_id] = PillarTwoVectorEngine(
                        lancedb_dir=sdir / "vectors.lance",
                        index_p1_db_path=sdir / "index_p1.db",
                        ledger_db_path=resolve_space_ledger_path(sdir),
                        space_id=scfg.space_id,
                    )
        self._executor = ThreadPoolExecutor(max_workers=4)

    def warmup(self) -> dict[str, Any]:
        """并发预热三支柱引擎（实体缓存/分词词典、LanceDB 表、HippoRAG 图谱缓存）。"""
        info: dict[str, Any] = {
            "p1_warmed": False,
            "p2_warmed": False,
            "p3_warmed": False,
            "p3_cache_hit": False,
        }
        f1 = self._executor.submit(self.p1.warmup_cache) if self.p1 is not None else None
        f2 = self._executor.submit(self.p2.warmup) if self.p2 is not None else None
        f3 = self._executor.submit(self.p3.warmup) if self.p3 is not None else None
        if f1 is not None:
            f1.result()
            info["p1_warmed"] = True
        if f2 is not None:
            f2.result()
            info["p2_warmed"] = True
        if f3 is not None:
            info["p3_warmed"] = f3.result()
            info["p3_cache_hit"] = bool(self.p3 is not None and self.p3._cache_hit)
        for sp_id, sdir in self.private_spaces.items():
            self._get_private_p1(sp_id, sdir)
        self._merged_tag_registry()
        return info

    def _get_private_p1(self, sp_id: str, sdir: Path) -> PillarOneEngine:
        """按文件 mtime/size 缓存私有空间 PillarOneEngine 并复用主词典与等价表。"""
        ledger_p = resolve_space_ledger_path(sdir)
        index_p = sdir / "index_p1.db"
        try:
            lst = ledger_p.stat()
            l_sig = (lst.st_mtime_ns, lst.st_size)
        except OSError:
            l_sig = (-1, -1)
        try:
            ist = index_p.stat()
            i_sig = (ist.st_mtime_ns, ist.st_size)
        except OSError:
            i_sig = (-1, -1)
        sig = (l_sig[0], l_sig[1], i_sig[0], i_sig[1])

        with self._private_p1_lock:
            cached = self._private_p1_cache.get(sp_id)
            if cached is not None and cached[0] == sig:
                return cached[1]
            if self._shared_equivalences is None:
                self._shared_equivalences = EntityEquivalenceMap.from_yaml(
                    self.entity_equivalences_path
                )
            if self._shared_glossary is None:
                self._shared_glossary = GlossaryIndex.from_yaml(self.glossary_path)
            inst = PillarOneEngine(
                ledger_db_path=ledger_p,
                index_p1_db_path=index_p,
                jieba_dict_path=self.jieba_dict_path,
                equivalences=self._shared_equivalences,
                glossary=self._shared_glossary,
            )
            self._private_p1_cache[sp_id] = (sig, inst)
            return inst

    @staticmethod
    def _load_yaml_tag_rules(yaml_path: Path) -> dict[str, dict[str, Any]]:
        if not yaml_path.exists():
            return {}
        data = yaml.safe_load(yaml_path.read_text(encoding="utf-8")) or {}
        rules: dict[str, dict[str, Any]] = {}
        for item in data.get("tags") or []:
            if isinstance(item, dict) and item.get("tag_name"):
                tname = str(item["tag_name"])
                try:
                    def_val = json.loads(str(item.get("default_value_json") or "null"))
                except json.JSONDecodeError:
                    def_val = item.get("default_value_json")
                rules[tname] = {
                    "tag_name": tname,
                    "namespace": str(item.get("namespace") or ""),
                    "display_name_cn": str(item.get("display_name_cn") or tname),
                    "description_cn": str(item.get("description_cn") or ""),
                    "value_type": str(item.get("value_type") or "string"),
                    "ui_priority": int(item.get("ui_priority") or 50),
                    "default_value": def_val,
                    "display_mode": str(item.get("display_mode") or "inline_badge"),
                    "status": str(item.get("status") or "active"),
                    "llm_handling_rule": str(item.get("llm_handling_rule") or ""),
                    "disclosure_required": bool(item.get("disclosure_required", False)),
                    "allowed_values": list(item.get("allowed_values") or []),
                }
        return rules

    @staticmethod
    def _file_sig(path: Path | None) -> tuple[int, int]:
        if path is None:
            return (-1, -1)
        try:
            st = path.stat()
            return (st.st_mtime_ns, st.st_size)
        except OSError:
            return (-1, -1)

    def _merged_tag_registry(self) -> dict[str, dict[str, Any]]:
        sig_parts: list[Any] = [len(self.tag_yaml_rules)]
        if self.official_dir is not None:
            sig_parts.append(("official_canon", self._file_sig(self.official_dir / "index_p1.db")))
        for sp_id in sorted(self.private_spaces):
            sdir = self.private_spaces[sp_id]
            sig_parts.append(
                (
                    sp_id,
                    self._file_sig(sdir / "index_p1.db"),
                    self._file_sig(resolve_space_ledger_path(sdir)),
                )
            )
        sig = tuple(sig_parts)
        with self._tag_reg_lock:
            if self._merged_tag_reg_cache is not None and self._merged_tag_reg_cache[0] == sig:
                return self._merged_tag_reg_cache[1]

            merged: dict[str, dict[str, Any]] = {
                k: {**v, "space_id": "official_canon"} for k, v in self.tag_yaml_rules.items()
            }
            if self.p1 is not None:
                for k, v in self.p1.get_tag_registry().items():
                    base = merged.get(k, {})
                    merged[k] = {
                        **v,
                        "llm_handling_rule": v.get("llm_handling_rule")
                        or base.get("llm_handling_rule", ""),
                        "disclosure_required": bool(
                            v.get("disclosure_required") or base.get("disclosure_required", False)
                        ),
                        "allowed_values": v.get("allowed_values") or base.get("allowed_values", []),
                        "space_id": "official_canon",
                    }
            for sp_id, sdir in self.private_spaces.items():
                p1_priv = self._get_private_p1(sp_id, sdir)
                for k, v in p1_priv.get_tag_registry().items():
                    # 严禁私有动态空间注册或覆盖官方 sys.* 系统命名空间标签
                    if k.startswith("sys.") or v.get("namespace") == "sys":
                        continue
                    merged[k] = {**v, "space_id": sp_id}
            self._merged_tag_reg_cache = (sig, merged)
            return merged

    def check_skeleton_drift(self) -> str:
        """比对静态缓存骨架 AGENTS.md 顶部版本锚定头与只读官方底账，检测版本漂移。"""
        if self.official_dir is None or not self.agents_md_path.exists():
            return ""
        ledger_path = self.official_dir / "ledger.db"
        if not ledger_path.exists():
            return ""
        text = self.agents_md_path.read_text(encoding="utf-8", errors="ignore")[:2500]
        m = re.search(r"<!--\s*GFL_SKELETON_META\s*(.*?)-->", text, re.DOTALL)
        if not m:
            return "AGENTS.md缺少版本锚定头，建议重跑build_agents_skeleton.py"
        meta: dict[str, str] = {}
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()

        with _open_ro(ledger_path) as conn:
            db_meta = {str(k): str(v) for k, v in conn.execute("SELECT key, value FROM db_meta")}
            seq_row = conn.execute("SELECT COALESCE(MAX(seq_id), 0) FROM changelog").fetchone()
            live_seq = str(int(seq_row[0]) if seq_row else 0)

        diffs: list[str] = []
        if meta.get("bound_schema_version") != db_meta.get("schema_version"):
            diffs.append(
                f"schema {meta.get('bound_schema_version')}!={db_meta.get('schema_version')}"
            )
        if meta.get("bound_ledger_seq_id") != live_seq:
            diffs.append(f"seq {meta.get('bound_ledger_seq_id')}!={live_seq}")
        if meta.get("bound_tag_registry_version") != db_meta.get("tag_registry_version"):
            diffs.append(
                f"tag_reg {meta.get('bound_tag_registry_version')}"
                f"!={db_meta.get('tag_registry_version')}"
            )
        if diffs:
            return f"静态骨架漂移({','.join(diffs)})，请重跑build_agents_skeleton.py"
        return ""

    def resolve_entities(self, names: list[str]) -> list[dict[str, Any]]:
        if self.p1 is None:
            return []
        return self.p1.resolve_entities(names)

    def get_media_asset(
        self, asset_id: str, *, space_id: str | None = None
    ) -> dict[str, Any] | None:
        """跨空间按需查询单条媒体资产（优先官方正史，可回退私有动态空间）。"""
        if space_id in (None, "official_canon") and self.p1 is not None:
            hit = self.p1.get_media_asset(asset_id)
            if hit is not None:
                hit["space_id"] = "official_canon"
                hit["media_pack_name"] = "official_canon_media"
                return hit
            if space_id == "official_canon":
                return None

        for sp_id, sdir in self.private_spaces.items():
            if space_id is not None and sp_id != space_id:
                continue
            p1_priv = self._get_private_p1(sp_id, sdir)
            hit = p1_priv.get_media_asset(asset_id)
            if hit is not None:
                hit["space_id"] = sp_id
                hit["media_pack_name"] = f"{sp_id}_media"
                return hit
        return None

    def search_media(
        self,
        *,
        query: str | None = None,
        doc_id: str | None = None,
        entity_id: str | None = None,
        work: str | None = None,
        asset_role: str | None = None,
        space_id: str | None = None,
        limit: int = 30,
    ) -> dict[str, Any]:
        """跨空间按关键词/文档/实体主动检索媒体资产元数据与角色汇总计数。"""
        capped_limit = max(1, min(int(limit), 100))
        merged: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        agg_role_counts: dict[str, int] = {}
        total_matched = 0

        if space_id in (None, "official_canon") and self.p1 is not None:
            res_off = self.p1.search_media(
                query=query,
                doc_id=doc_id,
                entity_id=entity_id,
                work=work,
                asset_role=asset_role,
                limit=capped_limit,
            )
            total_matched += int(res_off.get("total_matched", 0))
            for rk, rv in (res_off.get("role_counts") or {}).items():
                agg_role_counts[rk] = agg_role_counts.get(rk, 0) + int(rv)
            for item in res_off.get("items") or []:
                aid = str(item["asset_id"])
                if aid not in seen_ids:
                    seen_ids.add(aid)
                    item["space_id"] = "official_canon"
                    merged.append(item)

        if space_id != "official_canon":
            for sp_id, sdir in self.private_spaces.items():
                if space_id is not None and sp_id != space_id:
                    continue
                p1_priv = self._get_private_p1(sp_id, sdir)
                res_priv = p1_priv.search_media(
                    query=query,
                    doc_id=doc_id,
                    entity_id=entity_id,
                    work=work,
                    asset_role=asset_role,
                    limit=capped_limit,
                )
                added_here = 0
                for item in res_priv.get("items") or []:
                    aid = str(item["asset_id"])
                    if aid not in seen_ids:
                        seen_ids.add(aid)
                        item["space_id"] = sp_id
                        merged.append(item)
                        added_here += 1
                total_matched += max(added_here, int(res_priv.get("total_matched", 0)))
                for rk, rv in (res_priv.get("role_counts") or {}).items():
                    agg_role_counts[rk] = agg_role_counts.get(rk, 0) + int(rv)

        merged.sort(
            key=lambda x: (
                -int(x.get("_match_tier", 0)),
                -int(x.get("_role_w", 0)),
                str(x.get("_fname") or ""),
                str(x.get("asset_id") or ""),
            )
        )
        out: list[dict[str, Any]] = []
        for it in merged[:capped_limit]:
            clean = dict(it)
            for priv_k in ("_match_tier", "_role_w", "_fname"):
                clean.pop(priv_k, None)
            out.append(clean)
        return {
            "count": len(out),
            "total_matched": total_matched,
            "role_counts": dict(sorted(agg_role_counts.items())),
            "items": out,
        }

    def browse_catalog(
        self,
        axis: Literal["work", "entity", "time"],
        *,
        node_id: str | None = None,
        work: str | None = None,
        node_level: Literal["work", "doc_type", "doc", "section"] | None = None,
        entity_id: str | None = None,
        year_min: int | None = None,
        year_max: int | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        if self.p1 is None:
            return {"axis": axis, "items": []}
        res = self.p1.browse_catalog(
            axis,
            parent_node_id=node_id,
            work=work,
            node_level=node_level,
            entity_query=entity_id,
            start_year=year_min,
            end_year=year_max,
            limit=limit,
        )
        # 若请求 work 轴根目录且挂有私有动态空间，附加私有空间条目概览
        if axis == "work" and not node_id and not work and self.private_spaces:
            for sp_id, sdir in self.private_spaces.items():
                with _open_ro(sdir / "index_p1.db") as pconn:
                    cnt, chs = pconn.execute(
                        "SELECT COUNT(*), COALESCE(SUM(char_count), 0) FROM chunks"
                    ).fetchone()
                    if cnt:
                        res["items"].append(
                            {
                                "node_id": f"{sp_id}:root",
                                "parent_node_id": None,
                                "node_level": "space",
                                "work": sp_id,
                                "doc_type": "private_note",
                                "doc_id": None,
                                "section_id": None,
                                "title_cn": f"私有空间：{sp_id}",
                                "canon_tier": 50,
                                "chunk_count": int(cnt),
                                "char_count": int(chs),
                                "cg_refs": [],
                                "summary_cn": "个人考据笔记与非破坏性热覆写断言空间",
                            }
                        )
        return res

    def fetch_context(
        self,
        record_id: str,
        *,
        end_record_id: str | None = None,
        before_lines: int = 10,
        after_lines: int = 10,
        include_translations: bool = True,
        max_tokens: int = 3000,
    ) -> dict[str, Any]:
        # 先查私有空间记录（前缀或直接命中），再回退官方只读底账
        for sp_id, sdir in self.private_spaces.items():
            try:
                p1_priv = self._get_private_p1(sp_id, sdir)
                ctx = p1_priv.fetch_context(
                    record_id,
                    end_record_id=end_record_id,
                    before_lines=before_lines,
                    after_lines=after_lines,
                    include_translations=include_translations,
                    max_tokens=max_tokens,
                )
                ctx["space_id"] = sp_id
                return ctx
            except KeyError:
                continue
        if self.p1 is None:
            raise KeyError(f"未挂载任何底账库，无法查找 {record_id}")
        ctx = self.p1.fetch_context(
            record_id,
            end_record_id=end_record_id,
            before_lines=before_lines,
            after_lines=after_lines,
            include_translations=include_translations,
            max_tokens=max_tokens,
        )
        ctx["space_id"] = "official_canon"

        # 叠加挂载私有空间针对该上下文不可变锚点(doc_id/section_id/record_id)的非破坏性热覆写
        if self.private_spaces:
            line_rids = {str(item.get("record_id")) for item in ctx.get("lines") or []}
            line_rids.add(record_id)
            doc_id = str(ctx.get("doc_id") or "")
            sec_id = str(ctx.get("section_id") or "")
            merged_reg = self._merged_tag_registry()
            overlay_facets: dict[str, Any] = {}
            overlay_assertions: list[dict[str, Any]] = []
            for sp_id, sdir in self.private_spaces.items():
                with _open_ro(resolve_space_ledger_path(sdir)) as pconn:
                    for tbl, tid, tname, tval_raw, prio, reason in pconn.execute(
                        """
                        SELECT target_table, target_id, tag_name, tag_value_json, priority, reason
                        FROM tag_assertions
                        WHERE active = 1
                        ORDER BY priority DESC, updated_at DESC
                        """
                    ).fetchall():
                        stbl, stid, stname = str(tbl), str(tid), str(tname)
                        if stbl not in {"documents", "sections", "raw_units"}:
                            continue
                        if stname.startswith("sys."):
                            continue
                        matched = (
                            (stbl == "documents" and stid == doc_id)
                            or (stbl == "sections" and stid == sec_id)
                            or (stbl == "raw_units" and stid in line_rids)
                        )
                        if not matched:
                            continue
                        try:
                            val = json.loads(str(tval_raw))
                        except json.JSONDecodeError:
                            val = str(tval_raw)
                        overlay_facets.setdefault(stname, val)
                        overlay_assertions.append(
                            {
                                "space_id": sp_id,
                                "target_table": stbl,
                                "target_id": stid,
                                "tag_name": stname,
                                "value": val,
                                "priority": int(prio),
                                "reason": str(reason or ""),
                            }
                        )
            if overlay_assertions:
                ctx["overlay_assertions"] = overlay_assertions
                ctx["reflected_tags"] = self.p1.reflect_tags(overlay_facets, merged_reg)
        return ctx

    def list_open_cases(
        self,
        *,
        status: str | None = None,
        entity_id: str | None = None,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        """只读检索旁挂在动态空间中的悬案观察簿（open_cases）。"""
        items: list[dict[str, Any]] = []
        for sp_id, sdir in self.private_spaces.items():
            ledger_p = resolve_space_ledger_path(sdir)
            if not ledger_p.exists():
                continue
            with _open_ro(ledger_p) as pconn:
                has_tbl = (
                    pconn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='open_cases'"
                    ).fetchone()
                    is not None
                )
                if not has_tbl:
                    continue
                where = ["1=1"]
                params: list[Any] = []
                if status:
                    where.append("status = ?")
                    params.append(status)
                rows = pconn.execute(
                    f"""
                    SELECT case_id, title, summary_cn, involved_entity_ids_json,
                           anchor_refs_json, hypotheses_json, status, priority,
                           created_at, updated_at
                    FROM open_cases
                    WHERE {" AND ".join(where)}
                    ORDER BY priority DESC, updated_at DESC
                    LIMIT ?
                    """,
                    (*params, max(limit * 2, 50)),
                ).fetchall()
                target_case_eids: set[str] | None = None
                if entity_id:
                    expanded = (
                        self.p1.equivalences.expand_entity_ids([entity_id])
                        if self.p1 is not None
                        else [entity_id]
                    )
                    target_case_eids = set(expanded)
                for row in rows:
                    eids = json.loads(row[3] or "[]")
                    if target_case_eids is not None and not (target_case_eids & set(eids)):
                        continue
                    items.append(
                        {
                            "space_id": sp_id,
                            "case_id": str(row[0]),
                            "title": str(row[1]),
                            "summary_cn": str(row[2]),
                            "involved_entity_ids": eids,
                            "anchor_refs": json.loads(row[4] or "[]"),
                            "hypotheses": json.loads(row[5] or "[]"),
                            "status": str(row[6]),
                            "priority": int(row[7]),
                            "created_at": str(row[8]),
                            "updated_at": str(row[9]),
                        }
                    )
        items.sort(
            key=lambda it: (int(it["priority"]), str(it["updated_at"])),
            reverse=True,
        )
        return items[:limit]

    def inspect_tag_registry(
        self,
        *,
        tag_keys: list[str] | None = None,
        namespace: str | None = None,
        space_id: str | None = None,
    ) -> dict[str, Any]:
        merged = self._merged_tag_registry()
        items: list[dict[str, Any]] = []
        key_set = set(tag_keys) if tag_keys else None
        for tname, meta in sorted(merged.items()):
            if key_set is not None and tname not in key_set:
                continue
            if namespace and meta.get("namespace") != namespace:
                continue
            if space_id and meta.get("space_id") != space_id:
                continue
            items.append(meta)
        return {"count": len(items), "tags": items}

    def _ensure_private_jieba(self) -> None:
        if self.p1 is not None:
            self.p1._ensure_jieba()
            return
        if not self._private_jieba_loaded:
            jieba.initialize()
            if self.jieba_dict_path and self.jieba_dict_path.exists():
                jieba.load_userdict(str(self.jieba_dict_path))
            self._private_jieba_loaded = True

    def _get_private_p2(self, sp_id: str, sdir: Path) -> PillarTwoVectorEngine | None:
        inst = self.private_p2.get(sp_id)
        if inst is None:
            inst = PillarTwoVectorEngine(
                lancedb_dir=sdir / "vectors.lance",
                index_p1_db_path=sdir / "index_p1.db",
                ledger_db_path=resolve_space_ledger_path(sdir),
                space_id=sp_id,
            )
            self.private_p2[sp_id] = inst
        return inst if inst.is_ready() else None

    def _private_effective_max_tier(self, sp_id: str, canon_max_tier: int) -> int:
        scfg = self.registry.get(sp_id)
        default_tier = int(scfg.default_canon_tier) if scfg is not None else 50
        return max(int(canon_max_tier), default_tier, 50)

    def _extract_private_fts_terms(self, query: str, *, max_terms: int = 28) -> list[str]:
        self._ensure_private_jieba()
        raw_toks: list[str] = []
        for raw in jieba.cut_for_search(query):
            cleaned = re.sub(
                r"[\s\"'*():^{}\[\]\\/.,!?;，。！？；：（）【】《》“”‘’、\-]+",
                "",
                raw,
            ).strip()
            if not cleaned:
                continue
            raw_toks.append(cleaned)
            if (
                len(cleaned) >= 3
                and cleaned[0] in _LEADING_VERB_CHARS
                and re.fullmatch(r"[\u4e00-\u9fff]+", cleaned)
            ):
                tail = cleaned[1:]
                if tail not in _PRIVATE_FTS_STOPWORDS:
                    raw_toks.append(tail)

        dedup = list(dict.fromkeys(raw_toks))
        multi_or_year: list[tuple[int, int, int, str]] = []
        fallback_single: list[str] = []
        for idx, tok in enumerate(dedup):
            if tok in _PRIVATE_FTS_STOPWORDS:
                continue
            is_year = bool(re.fullmatch(r"(?:19|20|21)\d{2}", tok))
            is_alnum_code = len(tok) >= 2 and bool(re.fullmatch(r"[A-Za-z0-9_.\-]+", tok))
            if len(tok) >= 2 or is_year:
                pri = 1 if tok in _PRIVATE_FTS_STRUCTURAL_WORDS else 0
                if is_year or is_alnum_code:
                    pri = 0
                multi_or_year.append((pri, -len(tok), idx, tok))
            elif tok.isalnum():
                fallback_single.append(tok)

        if multi_or_year:
            multi_or_year.sort(key=lambda x: (x[0], x[1], x[2]))
            return [item[3] for item in multi_or_year[:max_terms]]
        return fallback_single[:max_terms]

    def _search_private_space(
        self,
        space_id: str,
        sdir: Path,
        query: str,
        *,
        works: list[str] | None = None,
        limit: int = 12,
    ) -> list[PayloadHit]:
        terms = self._extract_private_fts_terms(query, max_terms=28)
        if not terms:
            return []
        fts_expr = " OR ".join('"' + t.replace('"', "") + '"' for t in terms)

        where_parts = ["chunks_fts MATCH ?", "c.status = 'active'", "c.index_in_rag = 1"]
        params: list[Any] = [fts_expr]
        if works and "private_note" not in works and space_id not in works:
            w_ph = ",".join("?" for _ in works)
            where_parts.append(f"json_extract(c.facets_json, '$.\"core.work\"') IN ({w_ph})")
            params.extend(works)
        where_sql = " AND ".join(where_parts)
        params.append(limit)

        with _open_ro(sdir / "index_p1.db") as iconn:
            rows = iconn.execute(
                f"""
                SELECT c.chunk_id, c.doc_id, c.section_id, c.start_record_id, c.end_record_id,
                       c.canon_tier, c.status, c.raw_hash, c.raw_text, c.facets_json,
                       bm25(chunks_fts, 2.0, 3.0, 1.0) AS rank_score
                FROM chunks_fts
                JOIN chunks c ON chunks_fts.chunk_id = c.chunk_id
                WHERE {where_sql}
                ORDER BY rank_score ASC
                LIMIT ?
                """,
                params,
            ).fetchall()

        merged_reg = self._merged_tag_registry()
        p1_helper = self._get_private_p1(space_id, sdir)
        hits: list[PayloadHit] = []
        for r in rows:
            cid, did, sid, s_rid, e_rid, tier, status, rhash, rtxt, fj, rscore = r
            facets = json.loads(fj or "{}")
            hits.append(
                PayloadHit(
                    chunk_id=str(cid),
                    doc_id=str(did),
                    section_id=str(sid),
                    start_record_id=str(s_rid),
                    end_record_id=str(e_rid),
                    space_id=space_id,
                    work=str(facets.get("core.work") or "private_note"),
                    doc_type=str(facets.get("core.doc_type") or "private_note"),
                    canon_tier=int(tier),
                    status=str(status),
                    title_cn=str(facets.get("core.title_cn") or did),
                    section_title_cn=str(facets.get("core.section_title_cn") or sid),
                    text=str(rtxt),
                    score=round(1.0 / (1.0 + abs(float(rscore))), 4),
                    raw_hash=str(rhash),
                    facets=facets,
                    reflected_tags=p1_helper.reflect_tags(facets, merged_reg),
                )
            )
        return hits

    def _apply_hot_overlay(
        self,
        hits: list[PayloadHit],
        merged_reg: dict[str, dict[str, Any]],
    ) -> list[PayloadHit]:
        """将私有空间针对官方不可变锚点(doc_id/section_id/record_id)的断言非破坏性热叠加到命中切片。"""
        if not self.private_spaces or self.official_dir is None or not hits:
            return hits

        official_cids = [h.chunk_id for h in hits if h.space_id == "official_canon"]
        if not official_cids:
            return hits

        # 先从挂载私有空间拉取 active 断言；若无断言直接返回（避免任何多余只读查询）
        all_assertions: list[tuple[str, str, str, str, int, str]] = []
        for sp_id, sdir in self.private_spaces.items():
            with _open_ro(resolve_space_ledger_path(sdir)) as pconn:
                for row in pconn.execute(
                    """
                    SELECT target_table, target_id, tag_name, tag_value_json, priority
                    FROM tag_assertions
                    WHERE active = 1
                    ORDER BY priority DESC, updated_at DESC
                    """
                ).fetchall():
                    tbl, tid, tname = str(row[0]), str(row[1]), str(row[2])
                    if tbl in {"documents", "sections", "raw_units"} and not tname.startswith(
                        "sys."
                    ):
                        all_assertions.append((tbl, tid, tname, str(row[3]), int(row[4]), sp_id))

        if not all_assertions:
            return hits

        # 若有针对 raw_units 的断言，仅按主键精确反查那些被断言的 record_id
        asserted_rids = sorted({tid for tbl, tid, *_ in all_assertions if tbl == "raw_units"})
        chunk_records: dict[str, set[str]] = {}
        if asserted_rids:
            chunk_bounds: dict[str, tuple[str, int, int]] = {}
            ph = ",".join("?" for _ in official_cids)
            with _open_ro(self.official_dir / "index_p1.db") as iconn:
                for cid, sid, su, eu in iconn.execute(
                    f"SELECT chunk_id, section_id, start_unit_order, end_unit_order "
                    f"FROM chunks WHERE chunk_id IN ({ph})",
                    official_cids,
                ).fetchall():
                    chunk_bounds[str(cid)] = (str(sid), int(su), int(eu))

            rph = ",".join("?" for _ in asserted_rids)
            with _open_ro(self.official_dir / "ledger.db") as lconn:
                rid_loc = [
                    (str(r[0]), str(r[1]), int(r[2]))
                    for r in lconn.execute(
                        "SELECT record_id, section_id, unit_order "
                        f"FROM raw_units WHERE record_id IN ({rph})",
                        asserted_rids,
                    ).fetchall()
                ]
            for cid, (sid, su, eu) in chunk_bounds.items():
                matched_rids = {
                    rid for rid, r_sec, uo in rid_loc if r_sec == sid and su <= uo <= eu
                }
                if matched_rids:
                    chunk_records[cid] = matched_rids

        assert self.p1 is not None
        out: list[PayloadHit] = []
        for h in hits:
            if h.space_id != "official_canon":
                out.append(h)
                continue
            rids = chunk_records.get(h.chunk_id, {h.start_record_id, h.end_record_id})
            new_facets = dict(h.facets)
            overlay_changed = False
            best_prio: dict[str, int] = {}
            for tbl, tid, tname, tval_raw, prio, sp_id in all_assertions:
                matched = (
                    (tbl == "documents" and tid == h.doc_id)
                    or (tbl == "sections" and tid == h.section_id)
                    or (tbl == "raw_units" and tid in rids)
                )
                if not matched:
                    continue
                if prio < best_prio.get(tname, -1):
                    continue
                best_prio[tname] = prio
                try:
                    new_facets[tname] = json.loads(tval_raw)
                except json.JSONDecodeError:
                    new_facets[tname] = tval_raw
                new_facets.setdefault("sys.hot_overlay_spaces", [])
                if sp_id not in new_facets["sys.hot_overlay_spaces"]:
                    new_facets["sys.hot_overlay_spaces"].append(sp_id)
                overlay_changed = True

            if overlay_changed:
                reflected = self.p1.reflect_tags(new_facets, merged_reg)
                out.append(h.model_copy(update={"facets": new_facets, "reflected_tags": reflected}))
            else:
                out.append(h)
        return out

    def _collect_tag_definitions(
        self,
        hits: list[PayloadHit],
        merged_reg: dict[str, dict[str, Any]],
    ) -> dict[str, dict[str, Any]]:
        """OOP 运行时反射：仅为本次实际命中切片出现的非默认标签组装处理规则字典。"""
        defs: dict[str, dict[str, Any]] = {}
        for h in hits:
            for tname, val in h.facets.items():
                meta = merged_reg.get(tname)
                if not meta or meta.get("status") != "active":
                    continue
                if val is None or val == meta.get("default_value"):
                    continue
                if tname not in defs:
                    defs[tname] = {
                        "display_name_cn": meta["display_name_cn"],
                        "description_cn": meta["description_cn"],
                        "value_type": meta["value_type"],
                        "llm_handling_rule": meta.get("llm_handling_rule", ""),
                        "disclosure_required": bool(meta.get("disclosure_required", False)),
                        "allowed_values": meta.get("allowed_values", []),
                        "space_id": meta.get("space_id", "official_canon"),
                    }
        return defs

    @staticmethod
    def _matches_year_range(hit: PayloadHit, year_min: int | None, year_max: int | None) -> bool:
        if year_min is None and year_max is None:
            return True
        y0 = hit.facets.get("core.story_year_min")
        y1 = hit.facets.get("core.story_year_max")
        if y0 is None and y1 is None:
            return True
        hi = int(y1 if y1 is not None else y0)
        lo = int(y0 if y0 is not None else y1)
        if year_min is not None and hi < year_min:
            return False
        return not (year_max is not None and lo > year_max)

    def _enrich_section_summaries(self, hits: list[PayloadHit]) -> list[PayloadHit]:
        """按 space_id 批量回查各空间 index_p1.db book_tree_nodes(section_id, summary_cn)。"""
        if not hits:
            return hits
        sids_by_space: dict[str, list[str]] = {}
        for h in hits:
            if h.section_id:
                sids_by_space.setdefault(h.space_id, []).append(h.section_id)
        if not sids_by_space:
            return hits

        sec_map: dict[tuple[str, str], str] = {}
        for sp_id, raw_sids in sids_by_space.items():
            sids = list(dict.fromkeys(raw_sids))
            idx_p: Path | None = None
            if sp_id == "official_canon" and self.official_dir is not None:
                idx_p = self.official_dir / "index_p1.db"
            elif sp_id in self.private_spaces:
                idx_p = self.private_spaces[sp_id] / "index_p1.db"
            if idx_p is None or not idx_p.exists():
                continue
            ph = ",".join("?" for _ in sids)
            with _open_ro(idx_p) as iconn:
                for sid, summ in iconn.execute(
                    f"SELECT section_id, summary_cn FROM book_tree_nodes "
                    f"WHERE node_level = 'section' AND section_id IN ({ph}) "
                    "AND summary_cn IS NOT NULL AND summary_cn != ''",
                    sids,
                ).fetchall():
                    sec_map[(sp_id, str(sid))] = str(summ).strip()

        if not sec_map:
            return hits
        out: list[PayloadHit] = []
        for h in hits:
            summ = sec_map.get((h.space_id, h.section_id), "")
            if not summ:
                out.append(h)
                continue
            new_facets = dict(h.facets)
            if not new_facets.get("core.summary_cn"):
                new_facets["core.summary_cn"] = summ
            out.append(
                h.model_copy(
                    update={
                        "section_summary_cn": h.section_summary_cn or summ,
                        "facets": new_facets,
                    }
                )
            )
        return out

    @staticmethod
    def _normalize_works(works: list[str] | None) -> list[str] | None:
        if not works:
            return None
        cleaned = [str(w).strip() for w in works if str(w).strip()]
        return cleaned or None

    @staticmethod
    def _filter_hits_by_works(hits: list[PayloadHit], works: list[str] | None) -> list[PayloadHit]:
        if not works:
            return hits
        allowed = {str(w).strip() for w in works if str(w).strip()}
        if not allowed:
            return hits
        return [h for h in hits if h.work in allowed]

    def search_lore(
        self,
        query: str = "",
        *,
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
    ) -> SearchEnvelope:
        """统一多空间、多支柱检索引擎，严格输出 payload + bonus_signals 与 Token 硬截断。"""
        degraded_modes: list[str] = []
        pillar_lists: list[list[PayloadHit]] = []
        pillar_weights: list[float] = []
        pillar_names: list[str] = []
        expansions: list[str] = []
        graph_paths: list[str] = []
        retcon_map: dict[str, RetconAlert] = {}
        adjacent_list: list[AdjacentPointer] = []
        q_samples_by_cid: dict[str, QuarantineSample] = {}
        q_total = 0

        target_spaces = set(spaces) if spaces else None
        norm_works = self._normalize_works(works)

        # T4: mode="similar" 跨空间对称切片向量跳跃（支持来自/跳入私有空间 vectors.lance）
        if mode == "similar":
            if not (seed_record_id and seed_record_id.strip()):
                return SearchEnvelope(
                    query=query,
                    canon_max_tier=canon_max_tier,
                    used_tokens=0,
                    max_tokens=max_tokens,
                    total_candidates=0,
                    payload=[],
                    bonus_signals=BonusSignals(degraded_modes=["similar_missing_seed_record_id"]),
                )
            cand_engines: list[tuple[str, PillarTwoVectorEngine, int]] = []
            if self.p2 is not None and self.p2.is_ready():
                cand_engines.append(("official_canon", self.p2, canon_max_tier))
            for sp_id, sdir in self.private_spaces.items():
                p2_priv = self._get_private_p2(sp_id, sdir)
                if p2_priv is not None:
                    cand_engines.append(
                        (sp_id, p2_priv, self._private_effective_max_tier(sp_id, canon_max_tier))
                    )
            if not cand_engines:
                deg_tag = (
                    "pillar2_dependency_unavailable"
                    if self._p2_dep_missing
                    else "lancedb_not_ready"
                )
                return SearchEnvelope(
                    query=query or seed_record_id,
                    canon_max_tier=canon_max_tier,
                    used_tokens=0,
                    max_tokens=max_tokens,
                    total_candidates=0,
                    payload=[],
                    bonus_signals=BonusSignals(degraded_modes=[deg_tag]),
                )

            seed_space_id: str | None = None
            seed_info: tuple[str, str, Any] | None = None
            for sp_id, p2_eng, _ in cand_engines:
                seed_info = p2_eng.extract_seed_vector(seed_record_id, vector_view=vector_view)
                if seed_info is not None:
                    seed_space_id = sp_id
                    break
            if seed_info is None:
                return SearchEnvelope(
                    query=query or seed_record_id,
                    canon_max_tier=canon_max_tier,
                    used_tokens=0,
                    max_tokens=max_tokens,
                    total_candidates=0,
                    payload=[],
                    bonus_signals=BonusSignals(degraded_modes=["similar_seed_not_found"]),
                )

            seed_chunk_id, seed_doc_id, q_seed = seed_info
            search_engines = [
                (sp_id, p2_eng, eff_tier)
                for sp_id, p2_eng, eff_tier in cand_engines
                if target_spaces is None or sp_id in target_spaces
            ]
            raw_sim_hits: list[PayloadHit] = []
            total_sim_cands = 0
            for sp_id, p2_eng, eff_tier in search_engines:
                sim_env = p2_eng.search_by_seed_vector(
                    q_seed,
                    query_label=seed_record_id,
                    seed_chunk_id=seed_chunk_id if sp_id == seed_space_id else None,
                    seed_doc_id=seed_doc_id if sp_id == seed_space_id else None,
                    vector_view=vector_view,
                    exclude_same_doc=exclude_same_doc,
                    works=norm_works,
                    canon_max_tier=eff_tier,
                    limit=max(limit * 2, limit),
                    max_tokens=max_tokens * 2,
                )
                degraded_modes.extend(sim_env.bonus_signals.degraded_modes)
                raw_sim_hits.extend(self._filter_hits_by_works(sim_env.payload, norm_works))
                total_sim_cands += sim_env.total_candidates

            raw_sim_hits.sort(key=lambda h: (-h.score, h.canon_tier))
            sim_hits = self._enrich_section_summaries(raw_sim_hits)
            if year_min is not None or year_max is not None:
                sim_hits = [h for h in sim_hits if self._matches_year_range(h, year_min, year_max)]
            sim_hits = self._filter_hits_by_works(sim_hits, norm_works)
            # 仅当调用方提供非空 query 引导词时，可选走一遍 4B Reranker；否则保持纯同流形发散排序
            if query.strip() and sim_hits and self.reranker.rerank_url:
                kw_toks = [
                    k.strip()
                    for k in re.split(r"[\s/|,，、?？!！()（）]+", query)
                    if len(k.strip()) >= 2
                ]
                sim_hits, rr_deg = self.reranker.rerank(
                    query,
                    [sim_hits],
                    pillar_weights=[1.0],
                    pillar_names=["p2"],
                    query_intent=query_intent,
                    query_keywords=kw_toks,
                    limit=limit,
                )
                degraded_modes.extend(rr_deg)
            merged_reg = self._merged_tag_registry()
            overlaid_hits = self._filter_hits_by_works(
                self._apply_hot_overlay(sim_hits, merged_reg), norm_works
            )
            final_sim: list[PayloadHit] = []
            used_toks = 0
            for h in overlaid_hits[:limit]:
                meta_cost = estimate_tokens(f"{h.chunk_id} {h.title_cn} {h.section_title_cn}") + 16
                rem = max_tokens - used_toks - meta_cost
                if rem <= 40 and final_sim:
                    break
                b_txt, was_t = truncate_to_token_budget(h.text, max(40, rem))
                h_toks = meta_cost + estimate_tokens(b_txt)
                if final_sim and used_toks + h_toks > max_tokens:
                    break
                final_sim.append(h.model_copy(update={"text": b_txt, "truncated": was_t}))
                used_toks += h_toks
            tag_defs = self._collect_tag_definitions(final_sim, merged_reg)
            raw_b = BonusSignals(
                tag_definitions=tag_defs,
                degraded_modes=list(dict.fromkeys(d for d in degraded_modes if d)),
                skeleton_drift_warning=self.check_skeleton_drift(),
            )
            return SearchEnvelope(
                query=query or seed_record_id,
                canon_max_tier=canon_max_tier,
                used_tokens=used_toks,
                max_tokens=max_tokens,
                total_candidates=total_sim_cands,
                payload=final_sim,
                bonus_signals=compact_bonus_signals(raw_b, max_tokens=200),
            )

        use_official = self.p1 is not None and (
            target_spaces is None or "official_canon" in target_spaces
        )
        target_private = [
            (sp_id, sdir)
            for sp_id, sdir in self.private_spaces.items()
            if target_spaces is None or sp_id in target_spaces
        ]
        priv_p2_map: dict[str, PillarTwoVectorEngine] = {}
        for sp_id, sdir in target_private:
            p2_priv = self._get_private_p2(sp_id, sdir)
            if p2_priv is not None:
                priv_p2_map[sp_id] = p2_priv

        canon_query = query
        auto_eq_eids: list[str] = []
        if self.p1 is not None:
            canon_query, auto_eq_eids = self.p1.equivalences.canonicalize_query(query)
        expanded_entity_ids = (
            self.p1.equivalences.expand_entity_ids(entity_ids)
            if (self.p1 is not None and entity_ids)
            else entity_ids
        )
        embed_input_query = canon_query
        if self.p1 is not None and query_intent == "cross_lingual":
            gl_terms = self.p1.glossary.expand_query_terms(
                canon_query, cross_lingual=True, max_terms=4
            )
            q_low = canon_query.lower()
            clean_gl = [gt for gt in gl_terms if gt.lower() not in q_low][:2]
            if clean_gl:
                expansions.extend(clean_gl)
                embed_input_query = f"{canon_query} {' '.join(clean_gl)}"

        # 1) 并发执行独立只读阶段（Embed HTTP / 官方 FTS5 / 私有空间 FTS5）
        q_vec = None
        fetch_lim = max(limit * 2, 12)
        priv_fetch_lim = max(12, limit * 3)
        p1_w = {
            "factual_detail": 1.35,
            "macro_summary": 1.05,
            "entity_relation": 1.15,
            "cross_lingual": 1.30,
        }.get(query_intent, 1.0)
        p2_w = {
            "factual_detail": 1.10,
            "macro_summary": 1.35,
            "entity_relation": 1.10,
            "cross_lingual": 1.20,
        }.get(query_intent, 1.0)

        pool = getattr(self, "_executor", None)
        own_pool = False
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=4)
            own_pool = True

        try:
            emb_fut = None
            has_any_p2 = (use_official and self.p2 is not None) or bool(priv_p2_map)
            if mode in {"hybrid", "vector"} and has_any_p2:
                emb_fut = pool.submit(self.embedder.embed_query, embed_input_query)
            elif use_official and mode in {"hybrid", "vector"} and self.p2 is None:
                if self._p2_dep_missing:
                    degraded_modes.append("pillar2_dependency_unavailable")
                elif mode == "vector":
                    degraded_modes.append("lancedb_not_ready")

            p1_fut = None
            if use_official and self.p1 is not None and mode in {"hybrid", "lexical"}:
                p1_fut = pool.submit(
                    self.p1.search_lexical,
                    canon_query,
                    works=norm_works,
                    entity_ids=expanded_entity_ids,
                    canon_max_tier=canon_max_tier,
                    query_intent=query_intent,
                    limit=fetch_lim,
                    max_tokens=max_tokens * 2,
                )

            priv_p1_futs: list[tuple[str, Path, Any]] = []
            if mode in {"hybrid", "lexical"}:
                for sp_id, sdir in target_private:
                    priv_p1_futs.append(
                        (
                            sp_id,
                            sdir,
                            pool.submit(
                                self._search_private_space,
                                sp_id,
                                sdir,
                                canon_query,
                                works=norm_works,
                                limit=priv_fetch_lim,
                            ),
                        )
                    )

            if emb_fut is not None:
                q_vec, emb_err = emb_fut.result()
                if emb_err:
                    degraded_modes.append(emb_err)

            if p1_fut is not None:
                e1 = p1_fut.result()
                pillar_lists.append(e1.payload)
                pillar_weights.append(p1_w)
                pillar_names.append("p1")
                expansions.extend(e1.bonus_signals.query_expansions)
                for ra in e1.bonus_signals.retcon_alerts:
                    retcon_map[ra.retcon_id] = ra
                adjacent_list.extend(e1.bonus_signals.adjacent_pointers)
                q_total = max(q_total, int(e1.bonus_signals.quarantine_hits.total_hits))
                for qs in e1.bonus_signals.quarantine_hits.samples:
                    q_samples_by_cid.setdefault(qs.chunk_id, qs)

            for sp_id, _sdir, pf in priv_p1_futs:
                priv_hits = pf.result()
                if priv_hits:
                    pillar_lists.append(priv_hits)
                    pillar_weights.append(p1_w if priv_p2_map.get(sp_id) else 1.0)
                    pillar_names.append(f"private_p1:{sp_id}")

            # 2) 并发执行官方与私有空间向量及图谱支柱
            p2_fut = None
            p3_fut = None
            if use_official and self.p1 is not None:
                if mode in {"hybrid", "vector"} and self.p2 is not None and q_vec is not None:
                    p2_fut = pool.submit(
                        self.p2.search_vector,
                        canon_query,
                        q_vec,
                        works=norm_works,
                        canon_max_tier=canon_max_tier,
                        query_intent=query_intent,
                        limit=fetch_lim,
                        max_tokens=max_tokens * 2,
                    )
                if mode in {"hybrid", "graph"} and self.p3 is not None:
                    p3_fut = pool.submit(
                        self.p3.search_graph,
                        canon_query,
                        query_vec=q_vec,
                        works=norm_works,
                        seed_entity_ids=expanded_entity_ids,
                        canon_max_tier=canon_max_tier,
                        limit=fetch_lim,
                        max_tokens=max_tokens * 2,
                    )

            priv_p2_futs: list[tuple[str, Any]] = []
            priv_fallback_futs: list[tuple[str, Any]] = []
            if mode in {"hybrid", "vector"}:
                for sp_id, sdir in target_private:
                    p2_priv = priv_p2_map.get(sp_id)
                    if p2_priv is not None and q_vec is not None:
                        priv_max_tier = self._private_effective_max_tier(sp_id, canon_max_tier)
                        priv_p2_futs.append(
                            (
                                sp_id,
                                pool.submit(
                                    p2_priv.search_vector,
                                    canon_query,
                                    q_vec,
                                    works=norm_works,
                                    canon_max_tier=priv_max_tier,
                                    query_intent=query_intent,
                                    limit=priv_fetch_lim,
                                    max_tokens=max_tokens * 2,
                                ),
                            )
                        )
                    elif mode == "vector":
                        degraded_modes.append(f"private_vector_fallback_fts:{sp_id}")
                        priv_fallback_futs.append(
                            (
                                sp_id,
                                pool.submit(
                                    self._search_private_space,
                                    sp_id,
                                    sdir,
                                    canon_query,
                                    works=norm_works,
                                    limit=priv_fetch_lim,
                                ),
                            )
                        )

            if p2_fut is not None:
                e2 = p2_fut.result()
                pillar_lists.append(e2.payload)
                pillar_weights.append(p2_w)
                pillar_names.append("p2")
                q_total = max(q_total, int(e2.bonus_signals.quarantine_hits.total_hits))
                for qs in e2.bonus_signals.quarantine_hits.samples:
                    q_samples_by_cid.setdefault(qs.chunk_id, qs)
                degraded_modes.extend(e2.bonus_signals.degraded_modes)

            for sp_id, pf2 in priv_p2_futs:
                ep2 = pf2.result()
                degraded_modes.extend(ep2.bonus_signals.degraded_modes)
                if ep2.payload:
                    pillar_lists.append(ep2.payload)
                    pillar_weights.append(p2_w)
                    pillar_names.append(f"private_p2:{sp_id}")

            for sp_id, pfb in priv_fallback_futs:
                fb_hits = pfb.result()
                if fb_hits:
                    pillar_lists.append(fb_hits)
                    pillar_weights.append(1.0)
                    pillar_names.append(f"private_p1:{sp_id}")

            if p3_fut is not None:
                e3 = p3_fut.result()
                pillar_lists.append(e3.payload)
                p3_w = {
                    "factual_detail": 0.75,
                    "macro_summary": 1.00,
                    "entity_relation": 1.30,
                    "cross_lingual": 0.90,
                }.get(query_intent, 1.0)
                pillar_weights.append(p3_w)
                pillar_names.append("p3")
                q_total = max(q_total, int(e3.bonus_signals.quarantine_hits.total_hits))
                for qs in e3.bonus_signals.quarantine_hits.samples:
                    q_samples_by_cid.setdefault(qs.chunk_id, qs)
                expansions.extend(e3.bonus_signals.query_expansions)
                graph_paths.extend(e3.bonus_signals.graph_paths)
                degraded_modes.extend(e3.bonus_signals.degraded_modes)
        finally:
            if own_pool:
                pool.shutdown(wait=False)

        # 4) works 确定性硬闸门 + 年份范围软过滤（水合前与重排前严禁任何跨作品泄露）
        if norm_works:
            pillar_lists = [self._filter_hits_by_works(pl, norm_works) for pl in pillar_lists]
        if year_min is not None or year_max is not None:
            pillar_lists = [
                [h for h in plist if self._matches_year_range(h, year_min, year_max)]
                for plist in pillar_lists
            ]

        # T3: 精排前单条 SQL 批量回查章节摘要（透出至 PayloadHit.section_summary_cn 与 facets），
        # 让 4B Reranker、A/B 测试台与主代理全部直接受益
        flat_all: list[PayloadHit] = [h for pl in pillar_lists for h in pl]
        enriched_all = self._enrich_section_summaries(flat_all)
        enriched_by_key = {f"{h.space_id}::{h.chunk_id}": h for h in enriched_all}
        pillar_lists = [
            [enriched_by_key.get(f"{h.space_id}::{h.chunk_id}", h) for h in pl]
            for pl in pillar_lists
        ]

        # 5) 跨空间纯文本 Cross-Encoder 精排融合（规范化对称查询 + 意图关键词窗口 + P3槽位隔离）
        if self.p1 is not None:
            self.p1._ensure_jieba()
        kw_tokens = list(
            dict.fromkeys(
                [
                    t.strip()
                    for part in re.split(r"[\s/|,，、?？!！()（）]+", canon_query)
                    if part.strip()
                    for t in (part.strip(), *jieba.lcut_for_search(part.strip()))
                    if len(t.strip()) >= 2
                ]
            )
        )
        for ex in expansions[:6]:
            if ex not in kw_tokens and len(ex) >= 2:
                kw_tokens.append(ex)

        query_entity_groups = (
            self.p1.extract_query_entity_groups(canon_query) if self.p1 is not None else []
        )
        merged_reg = self._merged_tag_registry()
        reranked_hits, rr_deg = self.reranker.rerank(
            canon_query,
            pillar_lists,
            pillar_weights=pillar_weights,
            pillar_names=pillar_names,
            query_intent=query_intent,
            query_keywords=kw_tokens,
            query_entity_groups=query_entity_groups or None,
            limit=limit * 2,
        )
        degraded_modes.extend(rr_deg)

        # 6) 私有热覆写叠加 + 终态 works 硬闸门 + Token 硬预算截断
        overlaid_hits = self._filter_hits_by_works(
            self._apply_hot_overlay(reranked_hits, merged_reg), norm_works
        )
        final_hits: list[PayloadHit] = []
        used_tokens = 0
        for h in overlaid_hits[:limit]:
            meta_cost = estimate_tokens(f"{h.chunk_id} {h.title_cn} {h.section_title_cn}") + 16
            rem = max_tokens - used_tokens - meta_cost
            if rem <= 40 and final_hits:
                break
            bounded_txt, was_trunc = truncate_to_token_budget(h.text, max(40, rem))
            hit_toks = meta_cost + estimate_tokens(bounded_txt)
            if final_hits and used_tokens + hit_toks > max_tokens:
                break
            final_hits.append(h.model_copy(update={"text": bounded_txt, "truncated": was_trunc}))
            used_tokens += hit_toks

        tag_defs = self._collect_tag_definitions(final_hits, merged_reg)
        q_samples = list(q_samples_by_cid.values())
        q_total = max(q_total, len(q_samples))
        q_notice = (
            f"隔离区（tier > {canon_max_tier}）另有 {q_total} 条潜在相关记录未在当前阈值展示；"
            "按需传 canon_max_tier=40（含 leak）或 50（含 private_notes）即可读取并分栏对照。"
            if q_total > 0
            else ""
        )

        dedup_deg = list(dict.fromkeys(d for d in degraded_modes if d))
        drift_warn = self.check_skeleton_drift()
        raw_bonus = BonusSignals(
            query_expansions=list(dict.fromkeys(expansions))[:16],
            graph_paths=list(dict.fromkeys(graph_paths))[:3],
            retcon_alerts=list(retcon_map.values())[:8],
            quarantine_hits=QuarantineSignal(
                total_hits=q_total,
                samples=q_samples[:5],
                notice=q_notice,
            ),
            adjacent_pointers=adjacent_list[:8],
            tag_definitions=tag_defs,
            degraded_modes=dedup_deg,
            skeleton_drift_warning=drift_warn,
        )
        return SearchEnvelope(
            query=query,
            canon_max_tier=canon_max_tier,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            total_candidates=sum(len(pl) for pl in pillar_lists),
            payload=final_hits,
            bonus_signals=compact_bonus_signals(raw_bonus, max_tokens=200),
        )

    def brief_lore(
        self,
        query: str,
        *,
        works: list[str] | None = None,
        canon_max_tier: int = 50,
        max_sections: int = 5,
        quotes_per_section: int = 2,
        max_tokens: int = 3500,
    ) -> BriefLoreEnvelope:
        """零云端 Token 三层动态剧情速览：编年章节概览 + 跨作因果子图 + 章内定点原台词。"""
        degraded_modes: list[str] = []
        norm_works = self._normalize_works(works)
        if self.p1 is None or not query.strip():
            if self.p1 is None:
                degraded_modes.append("official_canon_not_mounted")
            return BriefLoreEnvelope(
                query=query,
                max_tokens=max_tokens,
                bonus_signals=BonusSignals(degraded_modes=degraded_modes),
            )

        canon_query, auto_eq_eids = self.p1.equivalences.canonicalize_query(query)
        self.p1._ensure_jieba()
        query_entity_groups = self.p1.extract_query_entity_groups(canon_query)
        expansions: list[str] = list(dict.fromkeys(auto_eq_eids))
        kw_tokens = list(
            dict.fromkeys(
                [
                    t.strip()
                    for part in re.split(r"[\s/|,，、?？!！()（）]+", canon_query)
                    if part.strip()
                    for t in (part.strip(), *jieba.lcut_for_search(part.strip()))
                    if len(t.strip()) >= 2
                ]
            )
        )
        for ex in expansions[:6]:
            if ex not in kw_tokens and len(ex) >= 2:
                kw_tokens.append(ex)

        pool = getattr(self, "_executor", None)
        own_pool = False
        if pool is None:
            pool = ThreadPoolExecutor(max_workers=4)
            own_pool = True

        q_total = 0
        q_samples_by_cid: dict[str, QuarantineSample] = {}
        retcon_map: dict[str, RetconAlert] = {}
        sec_cands: list[dict[str, Any]] = []
        causal_paths: list[str] = []
        causal_eids: list[str] = list(auto_eq_eids)

        try:
            # 1) 并发起跑：Embed HTTP + P1 审计词法兜底 + P3 图谱因果子图（若无向量需求直接跑 P3）
            emb_fut = (
                pool.submit(self.embedder.embed_query, canon_query)
                if self.p2 is not None and self.p2.is_ready()
                else None
            )
            p1_fut = pool.submit(
                self.p1.search_lexical,
                canon_query,
                works=norm_works,
                canon_max_tier=canon_max_tier,
                query_intent="macro_summary",
                limit=max(max_sections * 4, 16),
                max_tokens=max_tokens * 2,
            )

            q_vec: Any = None
            if emb_fut is not None:
                q_vec, emb_err = emb_fut.result()
                if emb_err:
                    degraded_modes.append(emb_err)
            elif self.p2 is None:
                degraded_modes.append(
                    "pillar2_dependency_unavailable"
                    if self._p2_dep_missing
                    else "lancedb_not_ready"
                )

            p3_fut = (
                pool.submit(
                    self.p3.search_graph,
                    canon_query,
                    query_vec=q_vec,
                    works=norm_works,
                    seed_entity_ids=auto_eq_eids or None,
                    canon_max_tier=canon_max_tier,
                    limit=max(8, max_sections * 2),
                    max_tokens=max_tokens * 2,
                    max_graph_paths=8,
                )
                if self.p3 is not None and self.p3.is_ready()
                else None
            )

            e1 = p1_fut.result()
            expansions.extend(e1.bonus_signals.query_expansions)
            for ra in e1.bonus_signals.retcon_alerts:
                retcon_map[ra.retcon_id] = ra
            q_total = max(q_total, int(e1.bonus_signals.quarantine_hits.total_hits))
            for qs in e1.bonus_signals.quarantine_hits.samples:
                q_samples_by_cid.setdefault(qs.chunk_id, qs)

            # 2) 三支柱混合章节召回：并发汇聚 P2 + P1（词法）+ P3（图谱）去重 section_id
            p2_sec_cands: list[dict[str, Any]] = []
            if self.p2 is not None and self.p2.is_ready() and q_vec is not None:
                if self.p2.has_tree_nodes():
                    p2_sec_cands = self.p2.search_tree_nodes(
                        q_vec,
                        works=norm_works,
                        canon_max_tier=canon_max_tier,
                        limit=max(max_sections * 2, 8),
                    )
                else:
                    e2_sec = self.p2.search_vector(
                        canon_query,
                        q_vec,
                        works=norm_works,
                        canon_max_tier=canon_max_tier,
                        query_intent="macro_summary",
                        limit=max(max_sections * 4, 16),
                        max_tokens=max_tokens * 2,
                    )
                    degraded_modes.extend(e2_sec.bonus_signals.degraded_modes)
                    q_total = max(q_total, int(e2_sec.bonus_signals.quarantine_hits.total_hits))
                    for qs in e2_sec.bonus_signals.quarantine_hits.samples:
                        q_samples_by_cid.setdefault(qs.chunk_id, qs)
                    by_p2_sec: dict[str, dict[str, Any]] = {}
                    for h in e2_sec.payload:
                        if not h.section_id:
                            continue
                        prev = by_p2_sec.get(h.section_id)
                        if prev is None or float(h.score) > float(prev["score"]):
                            ymn = h.facets.get("core.story_year_min")
                            ymx = h.facets.get("core.story_year_max")
                            by_p2_sec[h.section_id] = {
                                "section_id": h.section_id,
                                "doc_id": h.doc_id,
                                "work": h.work,
                                "doc_type": h.doc_type,
                                "title_cn": h.title_cn,
                                "section_title_cn": h.section_title_cn,
                                "summary_cn": h.section_summary_cn
                                or str(h.facets.get("core.summary_cn") or ""),
                                "story_year_min": int(ymn) if isinstance(ymn, int) else None,
                                "story_year_max": int(ymx) if isinstance(ymx, int) else None,
                                "canon_tier": int(h.canon_tier),
                                "score": float(h.score),
                            }
                    p2_sec_cands = sorted(
                        by_p2_sec.values(),
                        key=lambda x: (-float(x["score"]), int(x["canon_tier"])),
                    )[: max(max_sections * 3, 12)]

            # 复用本轮并行跑完的 P3 结果（零额外图谱开销）
            e3 = p3_fut.result() if p3_fut is not None else None
            if e3 is not None:
                degraded_modes.extend(e3.bonus_signals.degraded_modes)
                causal_paths = list(dict.fromkeys(e3.bonus_signals.graph_paths))[:8]
                for eid in e3.bonus_signals.query_expansions:
                    if eid not in causal_eids:
                        causal_eids.append(eid)
                q_total = max(q_total, int(e3.bonus_signals.quarantine_hits.total_hits))
                for qs in e3.bonus_signals.quarantine_hits.samples:
                    q_samples_by_cid.setdefault(qs.chunk_id, qs)

            def _hits_to_sec_list(hits: list[PayloadHit], cap: int) -> list[dict[str, Any]]:
                by_s: dict[str, dict[str, Any]] = {}
                for h in hits:
                    if not h.section_id:
                        continue
                    if norm_works and h.work not in norm_works:
                        continue
                    prev = by_s.get(h.section_id)
                    if prev is None or float(h.score) > float(prev["score"]):
                        ymn = h.facets.get("core.story_year_min")
                        ymx = h.facets.get("core.story_year_max")
                        by_s[h.section_id] = {
                            "section_id": h.section_id,
                            "doc_id": h.doc_id,
                            "work": h.work,
                            "doc_type": h.doc_type,
                            "title_cn": h.title_cn,
                            "section_title_cn": h.section_title_cn,
                            "summary_cn": h.section_summary_cn
                            or str(h.facets.get("core.summary_cn") or ""),
                            "story_year_min": int(ymn) if isinstance(ymn, int) else None,
                            "story_year_max": int(ymx) if isinstance(ymx, int) else None,
                            "canon_tier": int(h.canon_tier),
                            "score": float(h.score),
                        }
                return sorted(
                    by_s.values(),
                    key=lambda x: (-float(x["score"]), int(x["canon_tier"])),
                )[:cap]

            p1_sec_cands = _hits_to_sec_list(e1.payload, max(max_sections * 3, 12))
            p3_sec_cands = _hits_to_sec_list(
                e3.payload if e3 is not None else [], max(max_sections * 2, 8)
            )
            p1_hits_by_sec: dict[str, list[PayloadHit]] = {}
            for h in e1.payload:
                if h.section_id:
                    p1_hits_by_sec.setdefault(h.section_id, []).append(h)

            merged_sec_by_id: dict[str, dict[str, Any]] = {}
            for lst in (p1_sec_cands, p2_sec_cands, p3_sec_cands):
                for c in lst:
                    sid = str(c["section_id"])
                    if sid not in merged_sec_by_id:
                        merged_sec_by_id[sid] = dict(c)
                    else:
                        if not merged_sec_by_id[sid].get("summary_cn") and c.get("summary_cn"):
                            merged_sec_by_id[sid]["summary_cn"] = c["summary_cn"]
                        if merged_sec_by_id[sid].get("story_year_min") is None and (
                            c.get("story_year_min") is not None
                        ):
                            merged_sec_by_id[sid]["story_year_min"] = c["story_year_min"]
                            merged_sec_by_id[sid]["story_year_max"] = c.get("story_year_max")
            sec_cands = list(merged_sec_by_id.values())

            # 3) 批量补全 book_tree_nodes 摘要与 doc_timeline_links / facets 年份锚点
            if sec_cands and self.p1.index_p1_db_path.exists():
                sids = [str(c["section_id"]) for c in sec_cands if c.get("section_id")]
                dids = list(dict.fromkeys(str(c["doc_id"]) for c in sec_cands if c.get("doc_id")))
                with _open_ro(self.p1.index_p1_db_path) as iconn:
                    if sids:
                        ph_s = ",".join("?" for _ in sids)
                        for sid, did_r, wk_r, dt_r, st_r, ct_r, sum_r in iconn.execute(
                            f"""
                            SELECT section_id, doc_id, work, doc_type, title_cn,
                                   canon_tier, summary_cn
                            FROM book_tree_nodes
                            WHERE section_id IN ({ph_s})
                            """,
                            sids,
                        ).fetchall():
                            for c in sec_cands:
                                if c["section_id"] == str(sid):
                                    if sum_r and not c.get("summary_cn"):
                                        c["summary_cn"] = str(sum_r)
                                    if st_r and (
                                        not c.get("section_title_cn")
                                        or c["section_title_cn"] == c["section_id"]
                                    ):
                                        c["section_title_cn"] = str(st_r)
                                    if did_r and not c.get("doc_id"):
                                        c["doc_id"] = str(did_r)
                                    if wk_r and not c.get("work"):
                                        c["work"] = str(wk_r)
                                    if dt_r and not c.get("doc_type"):
                                        c["doc_type"] = str(dt_r)
                                    if ct_r is not None:
                                        c["canon_tier"] = int(ct_r)
                        dids = list(
                            dict.fromkeys(str(c["doc_id"]) for c in sec_cands if c.get("doc_id"))
                        )
                    if dids:
                        ph_d = ",".join("?" for _ in dids)
                        book_titles = {
                            str(r[0]): str(r[1])
                            for r in iconn.execute(
                                f"""
                                SELECT doc_id, title_cn FROM book_tree_nodes
                                WHERE node_level IN ('doc', 'book') AND doc_id IN ({ph_d})
                                """,
                                dids,
                            ).fetchall()
                            if r[1]
                        }
                        doc_years = {
                            str(r[0]): (
                                int(r[1]) if r[1] is not None else None,
                                int(r[2]) if r[2] is not None else None,
                            )
                            for r in iconn.execute(
                                f"""
                                SELECT doc_id, MIN(start_year), MAX(end_year)
                                FROM doc_timeline_links
                                WHERE doc_id IN ({ph_d})
                                GROUP BY doc_id
                                """,
                                dids,
                            ).fetchall()
                        }
                        for c in sec_cands:
                            did_s = str(c.get("doc_id") or "")
                            if did_s in book_titles and (
                                not c.get("title_cn") or c["title_cn"] == did_s
                            ):
                                c["title_cn"] = book_titles[did_s]
                            if c.get("story_year_min") is None and did_s in doc_years:
                                ymn, ymx = doc_years[did_s]
                                c["story_year_min"] = ymn
                                if c.get("story_year_max") is None:
                                    c["story_year_max"] = ymx

                    # 若 doc_timeline_links 仍缺年份，兜底读 chunks.facets_json
                    missing_year_sids = [
                        str(c["section_id"]) for c in sec_cands if c.get("story_year_min") is None
                    ]
                    if missing_year_sids:
                        ph_my = ",".join("?" for _ in missing_year_sids)
                        for sid_f, fj in iconn.execute(
                            f"""
                            SELECT section_id, facets_json FROM chunks
                            WHERE section_id IN ({ph_my})
                            GROUP BY section_id
                            """,
                            missing_year_sids,
                        ).fetchall():
                            try:
                                fobj = json.loads(fj or "{}")
                            except json.JSONDecodeError:
                                continue
                            ymn = fobj.get("core.story_year_min")
                            ymx = fobj.get("core.story_year_max")
                            for c in sec_cands:
                                if c["section_id"] == str(sid_f):
                                    if isinstance(ymn, int):
                                        c["story_year_min"] = ymn
                                    if isinstance(ymx, int):
                                        c["story_year_max"] = ymx

            if norm_works:
                sec_cands = [c for c in sec_cands if str(c.get("work") or "") in norm_works]

            # 4) Reranker 对三支柱候选章节统一打分，筛选 Top max_sections 并按编年排序
            selected_secs: list[BriefSectionItem] = []
            if sec_cands:
                cand_by_sid = {str(c["section_id"]): c for c in sec_cands}

                def _sec_dict_to_hit(c: dict[str, Any]) -> PayloadHit:
                    sid_s = str(c["section_id"])
                    enr = cand_by_sid.get(sid_s, c)
                    return PayloadHit(
                        chunk_id=sid_s,
                        doc_id=str(enr.get("doc_id") or ""),
                        section_id=sid_s,
                        start_record_id="",
                        end_record_id="",
                        work=str(enr.get("work") or ""),
                        doc_type=str(enr.get("doc_type") or ""),
                        canon_tier=int(enr.get("canon_tier") or 30),
                        status="active",
                        title_cn=str(enr.get("title_cn") or enr.get("doc_id") or ""),
                        section_title_cn=str(enr.get("section_title_cn") or sid_s),
                        section_summary_cn=str(enr.get("summary_cn") or ""),
                        text=str(
                            enr.get("summary_cn")
                            or enr.get("section_title_cn")
                            or enr.get("title_cn")
                            or ""
                        ),
                        score=float(c.get("score") or 0.0),
                    )

                sec_pillar_lists: list[list[PayloadHit]] = []
                sec_pillar_weights: list[float] = []
                sec_pillar_names: list[str] = []
                p1_sec_hits = [
                    _sec_dict_to_hit(c)
                    for c in p1_sec_cands
                    if str(c["section_id"]) in cand_by_sid
                ]
                if p1_sec_hits:
                    sec_pillar_lists.append(p1_sec_hits)
                    sec_pillar_weights.append(1.15)
                    sec_pillar_names.append("p1")
                p2_sec_hits = [
                    _sec_dict_to_hit(c)
                    for c in p2_sec_cands
                    if str(c["section_id"]) in cand_by_sid
                ]
                if p2_sec_hits:
                    sec_pillar_lists.append(p2_sec_hits)
                    sec_pillar_weights.append(1.10)
                    sec_pillar_names.append("p2")
                p3_sec_hits = [
                    _sec_dict_to_hit(c)
                    for c in p3_sec_cands
                    if str(c["section_id"]) in cand_by_sid
                ]
                if p3_sec_hits:
                    sec_pillar_lists.append(p3_sec_hits)
                    sec_pillar_weights.append(1.00)
                    sec_pillar_names.append("p3")

                reranked_sec_hits, rr_deg = self.reranker.rerank(
                    canon_query,
                    sec_pillar_lists,
                    pillar_weights=sec_pillar_weights,
                    pillar_names=sec_pillar_names,
                    query_intent="macro_summary",
                    query_keywords=kw_tokens,
                    query_entity_groups=query_entity_groups or None,
                    limit=max_sections,
                )
                reranked_sec_hits = self._filter_hits_by_works(reranked_sec_hits, norm_works)
                degraded_modes.extend(rr_deg)
                for rh in reranked_sec_hits[:max_sections]:
                    raw_c = cand_by_sid.get(rh.section_id, {})
                    selected_secs.append(
                        BriefSectionItem(
                            section_id=rh.section_id,
                            doc_id=rh.doc_id,
                            work=rh.work,
                            doc_type=rh.doc_type,
                            title_cn=rh.title_cn,
                            section_title_cn=rh.section_title_cn,
                            summary_cn=str(raw_c.get("summary_cn") or rh.section_summary_cn),
                            story_year_min=raw_c.get("story_year_min"),
                            story_year_max=raw_c.get("story_year_max"),
                            canon_tier=rh.canon_tier,
                            relevance_score=round(float(rh.score), 4),
                        )
                    )
                if not rr_deg and len(selected_secs) > 1:
                    top_rel = max(s.relevance_score for s in selected_secs)
                    if top_rel >= 0.60:
                        min_keep = min(0.25, top_rel * 0.35)
                        pruned = [s for s in selected_secs if s.relevance_score >= min_keep]
                        if pruned:
                            selected_secs = pruned
                selected_secs.sort(
                    key=lambda s: (
                        s.story_year_min is None,
                        s.story_year_min if s.story_year_min is not None else 9999,
                        -s.relevance_score,
                    )
                )

            # 5) 章内定点精选原台词（单次批量 LanceDB/SQLite + 1 次池化 Reranker 保底取回）
            if selected_secs and quotes_per_section > 0:
                sec_ids = [s.section_id for s in selected_secs]
                p2_by_sec: dict[str, list[PayloadHit]] = {}
                if self.p2 is not None and self.p2.is_ready() and q_vec is not None:
                    p2_by_sec = self.p2.search_chunks_in_sections(
                        q_vec,
                        section_ids=sec_ids,
                        canon_max_tier=canon_max_tier,
                        per_section_limit=max(quotes_per_section * 4, 6),
                    )

                p1_db_by_sec: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
                if self.p1 is not None and self.p1.index_p1_db_path.exists() and sec_ids:
                    ph_q = ",".join("?" for _ in sec_ids)
                    with _open_ro(self.p1.index_p1_db_path) as iconn:
                        for row_c in iconn.execute(
                            f"""
                            SELECT chunk_id, doc_id, section_id, start_record_id, end_record_id,
                                   canon_tier, status, raw_hash, raw_text, facets_json
                            FROM chunks
                            WHERE section_id IN ({ph_q}) AND index_in_rag = 1
                              AND canon_tier <= ? AND status = 'active'
                            ORDER BY section_id, chunk_order ASC
                            """,
                            (*sec_ids, int(canon_max_tier)),
                        ).fetchall():
                            p1_db_by_sec[str(row_c[2])].append(row_c)

                per_sec_pool_cap = max(quotes_per_section + 1, 3)
                sec_cands_map: dict[str, list[PayloadHit]] = {}
                pooled_by_cid: dict[str, PayloadHit] = {}
                kw_lower = [k.lower() for k in kw_tokens]

                for sec_item in selected_secs:
                    sid_cur = sec_item.section_id
                    p2_cands = list(p2_by_sec.get(sid_cur) or [])
                    p1_sec_cands_q: list[PayloadHit] = list(p1_hits_by_sec.get(sid_cur, []))
                    seen_p1_cid = {h.chunk_id for h in p1_sec_cands_q}

                    rows_c = p1_db_by_sec.get(sid_cur, [])
                    if rows_c:
                        scored_rows: list[tuple[int, int, Any]] = []
                        for ord_i, r in enumerate(rows_c):
                            if str(r[0]) in seen_p1_cid:
                                continue
                            txt_l = str(r[8] or "").lower()
                            kw_hit = sum(1 for k in kw_lower if k in txt_l)
                            if kw_hit > 0 or (not p2_cands and not p1_sec_cands_q):
                                scored_rows.append((kw_hit, -ord_i, r))
                        scored_rows.sort(key=lambda x: (-x[0], -x[1]))
                        for kw_hit, _neg_i, r in scored_rows[: max(quotes_per_section * 4, 6)]:
                            try:
                                fj = json.loads(r[9] or "{}")
                            except json.JSONDecodeError:
                                fj = {}
                            p1_sec_cands_q.append(
                                PayloadHit(
                                    chunk_id=str(r[0]),
                                    doc_id=str(r[1]),
                                    section_id=str(r[2]),
                                    start_record_id=str(r[3]),
                                    end_record_id=str(r[4]),
                                    work=str(fj.get("core.work") or sec_item.work),
                                    doc_type=str(fj.get("core.doc_type") or sec_item.doc_type),
                                    canon_tier=int(r[5]),
                                    status=str(r[6]),
                                    title_cn=sec_item.title_cn,
                                    section_title_cn=sec_item.section_title_cn,
                                    text=str(r[8] or ""),
                                    score=float(kw_hit + 0.1),
                                    raw_hash=str(r[7] or ""),
                                    facets=fj,
                                )
                            )

                    # 每章各自保留 P1/P2 去重后的 Top per_sec_pool_cap 条送入单次池化重排
                    merged_sec: dict[str, PayloadHit] = {}
                    for h in p2_cands:
                        merged_sec[h.chunk_id] = h
                    for h in p1_sec_cands_q:
                        if h.chunk_id not in merged_sec:
                            merged_sec[h.chunk_id] = h
                        elif float(h.score) > float(merged_sec[h.chunk_id].score):
                            merged_sec[h.chunk_id] = merged_sec[h.chunk_id].model_copy(
                                update={"score": max(float(h.score), 0.1)}
                            )
                    sec_list = sorted(merged_sec.values(), key=lambda x: -float(x.score))[
                        :per_sec_pool_cap
                    ]
                    sec_cands_map[sid_cur] = sec_list
                    for h in sec_list:
                        pooled_by_cid.setdefault(h.chunk_id, h)

                pooled_cands = list(pooled_by_cid.values())
                ce_scores: dict[str, float] = {}
                if pooled_cands:
                    rr_quotes, q_deg = self.reranker.rerank(
                        canon_query,
                        [pooled_cands],
                        pillar_weights=[1.0],
                        pillar_names=["p2"],
                        query_intent="factual_detail",
                        query_keywords=kw_tokens,
                        limit=len(pooled_cands),
                        pool_limit=len(pooled_cands),
                        max_per_doc=None,
                    )
                    degraded_modes.extend(q_deg)
                    for qh in rr_quotes:
                        ce_scores[qh.chunk_id] = float(qh.score)

                for sec_item in selected_secs:
                    cands_here = sec_cands_map.get(sec_item.section_id, [])
                    cands_here.sort(
                        key=lambda h: (
                            1 if h.chunk_id in ce_scores else 0,
                            ce_scores.get(h.chunk_id, float(h.score)),
                            float(h.score),
                        ),
                        reverse=True,
                    )
                    sec_item.key_quotes = [
                        BriefQuoteItem(
                            chunk_id=qh.chunk_id,
                            start_record_id=qh.start_record_id,
                            end_record_id=qh.end_record_id,
                            score=round(ce_scores.get(qh.chunk_id, float(qh.score)), 4),
                            text=qh.text,
                        )
                        for qh in cands_here[:quotes_per_section]
                    ]

        finally:
            if own_pool:
                pool.shutdown(wait=False)

        entity_names: list[str] = []
        seen_names: set[str] = set()
        if self.p1.ledger_db_path.exists():
            with _open_ro(self.p1.ledger_db_path) as lconn:
                _rmap, all_entities, _n2e, _al = self.p1._get_entity_index(lconn)
            for eid in causal_eids:
                ent = all_entities.get(eid)
                if ent:
                    cn = str(ent.get("canonical_name_cn") or eid)
                    if cn not in seen_names:
                        seen_names.add(cn)
                        entity_names.append(cn)
        for p_str in causal_paths:
            for part in re.split(
                r"\s*(?:<--|--)\([^)]+\)(?:-->|--)\s*",
                p_str.strip("[] "),
            ):
                nm = part.strip()
                if nm and nm not in seen_names:
                    seen_names.add(nm)
                    entity_names.append(nm)

        causal_subgraph = BriefCausalSubgraph(
            paths=causal_paths[:8],
            entities=entity_names[:20],
            entity_ids=causal_eids[:16],
        )

        # 7) 优先保底全部选中章节头与摘要，再均分剩余预算给各条 key_quotes（防止前几节挤掉第 5 节）
        quoted_rids: set[str] = set()
        used_tokens = estimate_tokens(" ".join(causal_subgraph.paths)) + 16
        sec_headers: list[tuple[BriefSectionItem, str]] = []
        for s in selected_secs:
            rem_sec = max(60, max_tokens - used_tokens - 16)
            if sec_headers and used_tokens + 40 > max_tokens:
                break
            b_sum, _ = truncate_to_token_budget(s.summary_cn, min(260, rem_sec))
            used_tokens += estimate_tokens(f"{s.title_cn} {s.section_title_cn} {b_sum}") + 16
            sec_headers.append((s, b_sum))

        remaining_for_quotes = max(0, max_tokens - used_tokens)
        total_quotes = sum(len(s.key_quotes) for s, _ in sec_headers)
        per_quote_budget = (
            max(140, min(320, remaining_for_quotes // total_quotes)) if total_quotes > 0 else 0
        )

        doc_media_by_id = (
            self.p1.collect_doc_media_refs(
                [s.doc_id for s, _ in sec_headers if s.doc_id],
                limit_per_doc=8,
            )
            if sec_headers
            else {}
        )

        bounded_secs: list[BriefSectionItem] = []
        for s, b_sum in sec_headers:
            bounded_quotes: list[BriefQuoteItem] = []
            for q_it in s.key_quotes:
                rem = min(per_quote_budget, max_tokens - used_tokens - 12)
                if rem <= 30:
                    break
                b_txt, was_trunc = truncate_to_token_budget(q_it.text, rem)
                q_cost = estimate_tokens(b_txt) + 12
                if used_tokens + q_cost > max_tokens:
                    break
                bounded_quotes.append(
                    q_it.model_copy(update={"text": b_txt, "truncated": was_trunc})
                )
                used_tokens += q_cost
                if q_it.start_record_id:
                    quoted_rids.add(q_it.start_record_id)
                if q_it.end_record_id:
                    quoted_rids.add(q_it.end_record_id)
            d_media = doc_media_by_id.get(s.doc_id, [])
            bounded_secs.append(
                s.model_copy(
                    update={
                        "summary_cn": b_sum,
                        "cg_refs": [m["asset_id"] for m in d_media],
                        "doc_media_refs": d_media,
                        "key_quotes": bounded_quotes,
                    }
                )
            )

        for ra in self.p1.collect_retcon_alerts(canon_query, expansions, quoted_rids):
            retcon_map[ra.retcon_id] = ra

        q_samples = list(q_samples_by_cid.values())
        q_total = max(q_total, len(q_samples))
        q_notice = (
            f"隔离区（tier > {canon_max_tier}）另有 {q_total} 条潜在相关记录未在当前阈值展示；"
            "按需传 canon_max_tier=40（含 leak）或 50（含 private_notes）即可读取并分栏对照。"
            if q_total > 0
            else ""
        )
        dedup_deg = list(dict.fromkeys(d for d in degraded_modes if d))
        raw_bonus = BonusSignals(
            query_expansions=list(dict.fromkeys(expansions))[:16],
            graph_paths=causal_paths[:3],
            retcon_alerts=list(retcon_map.values())[:8],
            quarantine_hits=QuarantineSignal(
                total_hits=q_total,
                samples=q_samples[:5],
                notice=q_notice,
            ),
            degraded_modes=dedup_deg,
            skeleton_drift_warning=self.check_skeleton_drift(),
        )
        return BriefLoreEnvelope(
            query=query,
            sections=bounded_secs,
            causal_subgraph=causal_subgraph,
            used_tokens=used_tokens,
            max_tokens=max_tokens,
            bonus_signals=compact_bonus_signals(raw_bonus, max_tokens=200),
        )
