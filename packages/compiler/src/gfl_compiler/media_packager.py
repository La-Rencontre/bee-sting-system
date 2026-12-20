"""WO-13 Phase B：基于人工审签清单的媒体解耦入库、双轨确定性锚点绑定与媒体包分发校验。"""

from __future__ import annotations

import contextlib
import hashlib
import json
import mimetypes
import re
import shutil
import sqlite3
import tarfile
import zipfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import yaml
from PIL import Image

from gfl_compiler.db.sqlite_store import append_changelog, extract_first_json, sha256_file
from gfl_engine.ingest.incremental_p1 import resolve_space_index_p1_path

IMAGE_EXTS = frozenset({".webp", ".png", ".jpg", ".jpeg", ".gif", ".bmp"})

# 已人工审签并批准全量入库的 22 个叶目录（共 3,713 张）
APPROVED_FULL_DIRS: tuple[str, ...] = (
    "site/img/aux",
    "site/img/cutscene",
    "site/img/doll",
    "site/img/g1cg",
    "site/img/head",
    "site/img/head/g1",
    "site/img/head/g2npc",
    "site/img/head/nc",
    "site/img/nc-portrait/full",
    "site/img/portrait",
    "site/img/seo_cover",
    "site/img/skin",
    "site/img/skin2",
    "site/img/skin3",
    "site/img/story",
    "site/img/story/theme",
    "site/ncmedia/art/cpt00",
    "site/ncmedia/art/cpt01",
    "site/ncmedia/art/cpt07",
    "site/ncmedia/art/cpt08",
    "site/ncmedia/art/sg",
    "site/theater/img/g1/crop",
)

# 经人工审签但按规则筛选入库的 3 个目录（白名单/去重后纳入，不属于新增未知目录）
APPROVED_FILTERED_DIRS: tuple[str, ...] = (
    "site/heights/art",
    "site/img/bg",
    "site/img/g2cg",
)

# 已审计确认为非剧情媒体 / 缩略图 / UI / 3D 骨架噪声目录（精确或前缀匹配）
EXCLUDED_NOISE_MEDIA_EXACT: frozenset[str] = frozenset(
    {
        "site/dorm3d",
        "site/img/art",
        "site/img/doll/cd",
        "site/img/doll/gameart",
        "site/img/enemy",
        "site/img/enemy/g1",
        "site/img/g1cc",
        "site/img/nc-portrait",
        "site/img/tiers",
        "site/img/weapon",
    }
)
EXCLUDED_NOISE_MEDIA_PREFIXES: tuple[str, ...] = (
    "site/img/thumb",
    "site/heights",
    "site/icons",
    "site/img/comics",
    "site/theater/pose-studio",
    "site/theater/spine",
    "site/world",
)

# #4 site/heights/art 仅保留 portrait 未收录的 3 张独有人物全身立绘
HEIGHTS_ART_WHITELIST: frozenset[str] = frozenset(
    {
        "CommanderFemale03.webp",
        "CommanderMale03.webp",
        "Helena.webp",
    }
)

# #12 site/img/bg 固定剔除的无价值占位图与废图（另加 highres_cgs.json 中的 35 张旧缩略桩）
BG_EXTRA_EXCLUDES: frozenset[str] = frozenset(
    {
        "BG_Green_Amusementpark_Night_02.webp",
        "白.webp",
    }
)

# #42 site/img/seo_cover/rcp_* 对应 elmo_rc_dolls 的确定性拼写映射
RCP_TO_RC_DOLL_KEY: dict[str, str] = {
    "anderson": "anderson",
    "antone": "anton",
    "artna": "atena",
    "beria": "beria",
    "dana": "dana",
    "idw": "idw",
    "jefuty": "jefuty",
    "karl": "carl",
    "kiril": "kirill",
    "lige": "lige",
    "lucia": "lucica",
    "m500": "m500",
    "m82": "m82",
    "mendo": "mendo",
    "noylu": "noylu",
    "oleg": "oleg",
    "p2000": "p2000",
    "philip": "philip",
    "suger": "sugar",
    "william": "william",
    "yuri": "yuri",
    "zevon": "jevon",
}

# img/g1cg 活动前缀与 g1 剧情书籍 ID 确定性映射（严格对应 lib.js）
G1CG_PREFIX_TO_BOOKS: dict[str, tuple[str, ...]] = {
    "bg-story-prologue": ("g1-ep-PROLOGUE",),
    "bg-cube": ("g1-ep-5.5",),
    "bg-arctic-warfare": ("g1-ep-7.5",),
    "bg-deep-dive": ("g1-ep-8.5",),
    "bg-singularity": ("g1-ep-10.5",),
    "bg-continuum-turbulence": ("g1-ep-10.75",),
    "bg-isomer": ("g1-ep-11.5",),
    "bg-shattered-connexion": ("g1-ep-11.75",),
    "bg-polarized-light": ("g1-ep-12.5",),
    "bg-dual-randomness": ("g1-ep-13.25",),
    "bg-mirror-stage": ("g1-ep-13.5",),
    "bg-poincar-recurrence": ("g1-ep-13.75",),
    "bg-poincare-recurrence": ("g1-ep-13.75",),
    "bg-fixed-point": ("g1-ep-13.875",),
    "bg-longitudinal-strain": ("g1-ep-13.9",),
    "bg-eclipses-saros": ("g1-ep-13.95",),
    "bg-slow-shock": ("g1-ep-14",),
    "bg-rabbithunt": ("g1-ev--8-2-1",),
    "bg-hitoribocchi": ("g1-ev--14-1-1",),
    "bg-va-11hall-a": ("g1-ev--32-1-1", "g1-side-va11"),
    "bg-freakypandemic": ("g1-ev--34-1-1First",),
    "bg-snowycapriccio": ("g1-ev--35-1-1First",),
    "bg-photostudiomystery": ("g1-ev--37-1-1",),
    "bg-dreamtheatre": ("g1-ev--38-0-1",),
    "bg-azureseas": ("g1-ev--40-1-1First",),
    "bg-butterflycocoon": ("g1-ev--42-1-1First",),
    "bg-bountyfeast": ("g1-ev--43-0-1",),
    "bg-mydevil-sfrontline": ("g1-ev--46-0-1",),
    "bg-one-coin-short": ("g1-ev--49-0-0",),
    "bg-lycan": ("g1-ev--52-0-1",),
    "bg-ak-15-mod": ("g1-side-memoir",),
}
_G1CG_PREFIXES_SORTED: tuple[str, ...] = tuple(
    sorted(G1CG_PREFIX_TO_BOOKS.keys(), key=len, reverse=True)
)

HEAD_VARIANT_ALIASES: dict[str, str] = {
    "klukay": "Klukai",
    "sprinfield": "Springfield",
    "mrsgray": "Gray",
    "mdr": "MDR",
}

ASSET_SPELLING_ALIASES: dict[str, str] = {
    "biyoca": "比悠卡",
    "macqiato": "玛绮朵",
    "dusevnyj": "杜莎妮",
    "charolic": "克罗丽科",
    "lene": "莱妮",
    "ots14": "闪电",
    "havier": "哈维尔",
    "zielinski": "泽林斯基",
    "koleda": "克莱妲",
    "cheyanne": "夏安",
    "mityl": "米蒂尔",
    "liushih": "刘莳",
    "faelynn": "芙铃",
    "eagletta": "伊格蕾塔",
    "ateraxis": "星渊",
    "lunasia": "露尼西亚",
    "nele": "奈乐",
    "klukay": "可露凯",
    "sprinfield": "春田",
    "mdr": "MDR",
}

_ALIAS_MATCH_STOPWORDS: frozenset[str] = frozenset(
    {
        "main",
        "story",
        "night",
        "room",
        "home",
        "head",
        "doll",
        "skin",
        "city",
        "base",
        "fire",
        "hero",
        "gift",
        "fall",
        "pray",
        "down",
        "wake",
        "crop",
        "zone",
        "girl",
        "girls",
        "last",
        "maid",
        "rain",
        "play",
        "game",
        "time",
        "line",
        "star",
        "blue",
        "dark",
        "boss",
        "back",
        "part",
        "page",
        "item",
        "test",
        "void",
        "echo",
        "seed",
        "cube",
        "gray",
        "grey",
        "lily",
        "tree",
        "door",
        "snow",
        "wind",
        "lake",
        "hill",
        "army",
        "unit",
        "team",
        "camp",
        "area",
        "hall",
        "code",
        "data",
        "book",
        "shop",
        "cafe",
        "park",
        "road",
        "port",
        "ship",
        "wing",
        "hand",
        "face",
        "eyes",
        "mind",
        "soul",
        "life",
        "dead",
        "kill",
        "auto",
        "none",
        "other",
        "extra",
        "event",
        "theme",
        "branch",
        "lounge",
        "lobby",
        "battle",
        "combat",
        "normal",
        "female",
        "male",
        "player",
        "unknown",
        "package",
        "gangster",
        "tutor",
        "mirror",
        "bridge",
        "tower",
        "ruins",
        "black",
        "white",
        "green",
        "yellow",
        "orange",
        "purple",
        "silver",
        "golden",
        "crystal",
        "shadow",
        "light",
        "ghost",
        "angel",
        "devil",
        "queen",
        "prince",
        "knight",
        "bishop",
        "memory",
        "dream",
        "office",
        "street",
        "train",
        "studio",
        "doctor",
        "nurse",
        "leader",
        "master",
        "agent",
        "phantom",
        "whisper",
        "patience",
        "twin",
        "twiner",
        "atlas",
        "arrow",
        "faith",
        "styx",
        "split",
        "puzzle",
        "special",
        "first",
        "second",
        "third",
        "chapter",
        "prologue",
        "theater",
        "codex",
        "profile",
        "preset",
        "random",
        "fixed",
        "point",
        "isomer",
        "slow",
        "shock",
        "zero",
        "charge",
        "linear",
        "strain",
        "forest",
        "kernel",
        "garden",
        "anchor",
        "matrix",
        "signal",
        "double",
        "single",
    }
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat()


def _norm_key(text: str) -> str:
    return re.sub(r"[\s·・\-_\"'“”‘’]+", "", text).lower()


def _norm_cg_stem(stem: str) -> str:
    cleaned = re.sub(r"-hd-[0-9a-f]+$", "", stem, flags=re.IGNORECASE)
    return re.sub(r"[^a-z0-9]+", "", cleaned.lower())


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_.\-]+", "_", value.strip()).strip("_").lower()
    return cleaned or "item"


def _load_js_json(path: Path) -> Any:
    text = path.read_text(encoding="utf-8")
    return extract_first_json(text)


@dataclass(slots=True)
class ApprovedMediaItem:
    """单条经审签准入的媒体源文件描述。"""

    source_path: Path
    source_archive: str  # 相对 ElmoLibrary 的路径（如 site/img/g1cg/2023newyear-office.webp）
    site_rel: str  # 相对 site/ 的路径（如 img/g1cg/2023newyear-office.webp）
    work: str
    asset_role: str
    asset_id: str


def _classify_approved_item(rel_dir: str, fname: str) -> tuple[str, str]:
    stem = Path(fname).stem
    low = stem.lower()
    if rel_dir in {"site/img/aux", "site/img/doll", "site/img/g1cg", "site/theater/img/g1/crop"}:
        role = {
            "site/img/aux": "aux_unit",
            "site/img/doll": "portrait",
            "site/img/g1cg": "story_cg",
            "site/theater/img/g1/crop": "story_cg",
        }[rel_dir]
        return "gfl1", role
    if rel_dir in {"site/img/head/g1", "site/img/skin"}:
        return "gfl1", ("avatar" if "head" in rel_dir else "skin")
    if rel_dir in {
        "site/img/cutscene",
        "site/img/head",
        "site/img/head/g2npc",
        "site/img/portrait",
        "site/heights/art",
        "site/img/skin2",
        "site/img/g2cg",
        "site/img/story/theme",
    }:
        role = {
            "site/img/cutscene": "cutscene_poster",
            "site/img/head": "avatar",
            "site/img/head/g2npc": "avatar",
            "site/img/portrait": "portrait",
            "site/heights/art": "portrait",
            "site/img/skin2": "skin",
            "site/img/g2cg": "story_cg",
            "site/img/story/theme": "chapter_cover",
        }[rel_dir]
        return "gfl2", role
    if rel_dir == "site/img/bg":
        is_cg = "-hd-" in fname or "cg" in low
        return "gfl2", ("story_cg" if is_cg else "scene_bg")
    if rel_dir == "site/img/story":
        if low.startswith("g1-"):
            return "gfl1", "chapter_cover"
        if low.startswith("nc-"):
            return "nc", "chapter_cover"
        if low.startswith("rc-"):
            return "rc", "chapter_cover"
        return "gfl2", "chapter_cover"
    if rel_dir == "site/img/head/nc":
        return "nc", "avatar"
    if rel_dir == "site/img/nc-portrait/full":
        return "nc", "portrait"
    if rel_dir == "site/img/skin3":
        return "nc", "skin"
    if rel_dir.startswith("site/ncmedia/art/"):
        return "nc", "story_cg"
    if rel_dir == "site/img/seo_cover":
        if low.startswith("rc_"):
            return "rc", "story_cg"
        if low.startswith("rcp_"):
            return "rc", "dossier_art"
        return "nc", "chapter_cover"
    return "gfl2", "other"


def collect_approved_elmo_media(
    elmo_root: Path,
) -> tuple[list[ApprovedMediaItem], dict[str, Any]]:
    """严格依据 elmo_media_final_manifest.md 准入名单筛选待入库图片。"""
    elmo_root = elmo_root.resolve()
    site_root = elmo_root / "site"
    items: list[ApprovedMediaItem] = []
    stats: dict[str, Any] = {
        "full_dirs": {},
        "filtered_dirs": {},
        "excluded_files_in_filtered_dirs": {},
    }

    def add_file(rel_dir: str, fpath: Path) -> None:
        source_archive = f"{rel_dir}/{fpath.name}"
        site_rel = (
            source_archive[len("site/") :] if source_archive.startswith("site/") else source_archive
        )
        work, role = _classify_approved_item(rel_dir, fpath.name)
        aid = f"elmo:media:{work}:{hashlib.sha256(source_archive.encode('utf-8')).hexdigest()[:12]}"
        items.append(
            ApprovedMediaItem(
                source_path=fpath,
                source_archive=source_archive,
                site_rel=site_rel,
                work=work,
                asset_role=role,
                asset_id=aid,
            )
        )

    # 1) 22 个全量目录
    for rel_dir in APPROVED_FULL_DIRS:
        dpath = elmo_root / rel_dir
        if not dpath.is_dir():
            stats["full_dirs"][rel_dir] = 0
            continue
        files = sorted(
            (p for p in dpath.iterdir() if p.is_file() and p.suffix.lower() in IMAGE_EXTS),
            key=lambda p: p.name.lower(),
        )
        for p in files:
            add_file(rel_dir, p)
        stats["full_dirs"][rel_dir] = len(files)

    # 2) #4 site/heights/art 仅保留 3 张独有全身立绘
    ha_dir = elmo_root / "site/heights/art"
    ha_kept = 0
    ha_excl: list[str] = []
    if ha_dir.is_dir():
        for p in sorted(
            (x for x in ha_dir.iterdir() if x.is_file() and x.suffix.lower() in IMAGE_EXTS),
            key=lambda x: x.name.lower(),
        ):
            if p.name in HEIGHTS_ART_WHITELIST:
                add_file("site/heights/art", p)
                ha_kept += 1
            else:
                ha_excl.append(p.name)
    stats["filtered_dirs"]["site/heights/art"] = {"kept": ha_kept, "dropped": len(ha_excl)}
    stats["excluded_files_in_filtered_dirs"]["site/heights/art"] = ha_excl

    # 3) #12 site/img/bg 剔除 35 旧缩略桩 + 白.webp + BG_Green_Amusementpark_Night_02.webp
    hrc_old_names: set[str] = set()
    hrc_path = site_root / "data" / "highres_cgs.json"
    if hrc_path.exists():
        hrc_obj = json.loads(hrc_path.read_text(encoding="utf-8"))
        for entry in hrc_obj.get("images") or []:
            old_p = str(entry.get("old") or "").strip()
            if old_p:
                hrc_old_names.add(Path(old_p).name)
    bg_drop_names = hrc_old_names | BG_EXTRA_EXCLUDES
    bg_dir = elmo_root / "site/img/bg"
    bg_all_files: list[Path] = []
    bg_kept = 0
    bg_excl: list[str] = []
    if bg_dir.is_dir():
        bg_all_files = sorted(
            (x for x in bg_dir.iterdir() if x.is_file() and x.suffix.lower() in IMAGE_EXTS),
            key=lambda x: x.name.lower(),
        )
        for p in bg_all_files:
            if p.name in bg_drop_names:
                bg_excl.append(p.name)
            else:
                add_file("site/img/bg", p)
                bg_kept += 1
    stats["filtered_dirs"]["site/img/bg"] = {"kept": bg_kept, "dropped": len(bg_excl)}
    stats["excluded_files_in_filtered_dirs"]["site/img/bg"] = bg_excl

    # 4) #34 site/img/g2cg 剔除与 bg 归一化同名的 31 张重复图
    bg_norms = {_norm_cg_stem(p.stem) for p in bg_all_files}
    g2cg_dir = elmo_root / "site/img/g2cg"
    g2cg_kept = 0
    g2cg_excl: list[str] = []
    if g2cg_dir.is_dir():
        for p in sorted(
            (x for x in g2cg_dir.iterdir() if x.is_file() and x.suffix.lower() in IMAGE_EXTS),
            key=lambda x: x.name.lower(),
        ):
            if _norm_cg_stem(p.stem) in bg_norms:
                g2cg_excl.append(p.name)
            else:
                add_file("site/img/g2cg", p)
                g2cg_kept += 1
    stats["filtered_dirs"]["site/img/g2cg"] = {"kept": g2cg_kept, "dropped": len(g2cg_excl)}
    stats["excluded_files_in_filtered_dirs"]["site/img/g2cg"] = g2cg_excl

    items.sort(key=lambda x: x.source_archive)
    return items, stats


def ensure_media_schema(conn: sqlite3.Connection) -> bool:
    """兼容迁移 ledger.db：移除 media_assets.sha256 的 UNIQUE 约束并补齐 entity_media_links。"""
    migrated = False
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='media_assets'"
    ).fetchone()
    if row is None:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_assets (
                asset_id TEXT PRIMARY KEY,
                work TEXT NOT NULL,
                source_archive TEXT NOT NULL,
                relative_path TEXT NOT NULL,
                file_ext TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                sha256 TEXT NOT NULL,
                canon_tier INTEGER NOT NULL,
                paired_caption TEXT,
                vlm_caption_json TEXT,
                vlm_summary_cn TEXT,
                meta_json TEXT NOT NULL DEFAULT '{}'
            )
            """
        )
    else:
        ddl = str(row[0] or "")
        # 检查 sha256 是否仍挂有 sqlite_autoindex UNIQUE 约束
        has_unique_idx = False
        for idx_row in conn.execute("PRAGMA index_list(media_assets)").fetchall():
            idx_name = str(idx_row[1])
            is_unique = int(idx_row[2]) == 1
            if not is_unique:
                continue
            cols = [str(c[2]) for c in conn.execute(f'PRAGMA index_info("{idx_name}")').fetchall()]
            if cols == ["sha256"]:
                has_unique_idx = True
                break
        if has_unique_idx or "sha256 TEXT NOT NULL UNIQUE" in ddl:
            conn.execute("DROP TABLE IF EXISTS _media_assets_migrated")
            conn.execute(
                """
                CREATE TABLE _media_assets_migrated (
                    asset_id TEXT PRIMARY KEY,
                    work TEXT NOT NULL,
                    source_archive TEXT NOT NULL,
                    relative_path TEXT NOT NULL,
                    file_ext TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    canon_tier INTEGER NOT NULL,
                    paired_caption TEXT,
                    vlm_caption_json TEXT,
                    vlm_summary_cn TEXT,
                    meta_json TEXT NOT NULL DEFAULT '{}'
                )
                """
            )
            conn.execute(
                """
                INSERT INTO _media_assets_migrated (
                    asset_id, work, source_archive, relative_path, file_ext,
                    size_bytes, sha256, canon_tier, paired_caption,
                    vlm_caption_json, vlm_summary_cn, meta_json
                )
                SELECT
                    asset_id, work, source_archive, relative_path, file_ext,
                    size_bytes, sha256, canon_tier, paired_caption,
                    vlm_caption_json, vlm_summary_cn, meta_json
                FROM media_assets
                """
            )
            conn.execute("DROP TABLE media_assets")
            conn.execute("ALTER TABLE _media_assets_migrated RENAME TO media_assets")
            migrated = True

    conn.execute("CREATE INDEX IF NOT EXISTS idx_media_assets_sha256 ON media_assets (sha256)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS entity_media_links (
            entity_id TEXT NOT NULL,
            asset_id TEXT NOT NULL,
            asset_role TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 50,
            work TEXT NOT NULL,
            source TEXT NOT NULL DEFAULT 'elmo_deterministic',
            PRIMARY KEY (entity_id, asset_id)
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_entity_media_links_entity "
        "ON entity_media_links (entity_id, priority DESC)"
    )
    conn.commit()
    return migrated


def _extract_unit_caption_and_id(
    item: ApprovedMediaItem,
) -> tuple[str, int]:
    """为每种角色定义代表性优先级与默认可读标题占位（会被官方元数据覆盖）。"""
    prio = {
        "portrait": 95,
        "dossier_art": 90,
        "story_cg": 85,
        "aux_unit": 80,
        "avatar": 60,
        "chapter_cover": 50,
        "scene_bg": 45,
        "cutscene_poster": 40,
        "skin": 20,
    }.get(item.asset_role, 30)
    return Path(item.source_archive).stem, prio


class _DeterministicAnchorResolver:
    """读取 ledger.db 权威主键与 Elmo 官方元数据文件，构建双轨确定性关联。"""

    def __init__(
        self,
        elmo_root: Path,
        lconn: sqlite3.Connection,
        *,
        manual_anchors_path: Path | None = None,
    ) -> None:
        self.elmo_root = elmo_root
        self.site_root = elmo_root / "site"
        self.data_dir = self.site_root / "data"
        self.lconn = lconn
        self.manual_anchors_path = (
            manual_anchors_path
            if manual_anchors_path is not None
            else Path(__file__).resolve().parents[4] / "config" / "media_manual_anchors.yaml"
        )

        # 1) 文档与章节主键索引
        self.docs: dict[str, tuple[str, str, str]] = {}
        for did, wk, dt, title in lconn.execute(
            "SELECT doc_id, work, doc_type, title_cn FROM documents"
        ).fetchall():
            self.docs[str(did)] = (str(wk), str(dt), str(title))

        self.book_to_doc: dict[str, str] = {}
        for ext_id, int_id in lconn.execute(
            "SELECT external_id, internal_id FROM external_id_map "
            "WHERE external_source='elmo_lib' AND internal_table='documents'"
        ).fetchall():
            self.book_to_doc[str(ext_id)] = str(int_id)
            self.book_to_doc[str(ext_id).lower()] = str(int_id)
        for row in lconn.execute("SELECT doc_id, meta_json FROM documents").fetchall():
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                bid = json.loads(str(row[1] or "{}")).get("elmo_book_id")
                if bid:
                    self.book_to_doc.setdefault(str(bid), str(row[0]))
                    self.book_to_doc.setdefault(str(bid).lower(), str(row[0]))

        # sections 映射: (doc_id, zero_based_ci_or_sec_id)
        self.sec_by_doc_ci: dict[tuple[str, int], str] = {}
        self.doc_first_sec: dict[str, str] = {}
        self.cg_stem_to_secs: dict[str, list[tuple[str, str]]] = defaultdict(list)
        self.rc_cg_stem_to_secs: dict[str, list[tuple[str, str]]] = defaultdict(list)
        for sid, did, sorder, sref, smeta_raw in lconn.execute(
            "SELECT section_id, doc_id, section_order, source_ref, meta_json "
            "FROM sections ORDER BY doc_id, section_order"
        ).fetchall():
            sid_s, did_s = str(sid), str(did)
            self.doc_first_sec.setdefault(did_s, sid_s)
            self.sec_by_doc_ci[(did_s, int(sorder) - 1)] = sid_s
            if sref and "#" in str(sref):
                m = re.search(r"#ch(\d+)$", str(sref))
                if m:
                    self.sec_by_doc_ci[(did_s, int(m.group(1)))] = sid_s
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                smeta = json.loads(str(smeta_raw or "{}"))
                for ref in smeta.get("cg_refs") or []:
                    ref_s = str(ref).split("?")[0]
                    st_norm = _norm_cg_stem(Path(ref_s).stem)
                    self.cg_stem_to_secs[st_norm].append((did_s, sid_s))
                    if did_s.startswith("rc:") or "/rc/img/cg/" in ref_s:
                        self.rc_cg_stem_to_secs[Path(ref_s).stem.lower()].append((did_s, sid_s))

        # raw_units 索引
        self.unit_by_sec_ord: dict[tuple[str, int], str] = {}
        self.sec_first_unit: dict[str, str] = {}
        self.doc_first_unit: dict[str, str] = {}
        self.skin_voice_units: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
        self.extras_units: dict[str, tuple[str, str, str, str | None]] = {}
        self.g1_doll_doc_ent: dict[str, str] = {}
        self.g2_doll_doc_ent: dict[str, str] = {}
        self.nc_doll_doc_ent: dict[str, str] = {}

        for rid, did, sid, uord, spk, eid in lconn.execute(
            "SELECT record_id, doc_id, section_id, unit_order, speaker_raw, entity_id "
            "FROM raw_units ORDER BY doc_id, section_id, unit_order"
        ).fetchall():
            rid_s, did_s, sid_s = str(rid), str(did), str(sid)
            self.unit_by_sec_ord[(sid_s, int(uord))] = rid_s
            self.sec_first_unit.setdefault(sid_s, rid_s)
            self.doc_first_unit.setdefault(did_s, rid_s)
            if did_s == "gfl1:voice:skins" and spk and str(spk).startswith("skin:"):
                skin_code = str(spk).split(":", 1)[1]
                self.skin_voice_units[skin_code].append((did_s, sid_s, rid_s))
            if did_s == "gfl1:codex:client_extras" and (
                rid_s.startswith("gfl1:codex:fairy:") or rid_s.startswith("gfl1:codex:squad:")
            ):
                parts = rid_s.split(":")
                if len(parts) >= 4:
                    self.extras_units[f"{parts[2]}:{parts[3]}"] = (
                        did_s,
                        sid_s,
                        rid_s,
                        str(eid) if eid else None,
                    )
            if eid:
                if did_s.startswith("gfl1:doll:"):
                    self.g1_doll_doc_ent.setdefault(did_s, str(eid))
                elif did_s.startswith("gfl2:doll:"):
                    self.g2_doll_doc_ent.setdefault(did_s, str(eid))
                elif did_s.startswith("nc:doll:"):
                    self.nc_doll_doc_ent.setdefault(did_s, str(eid))

        # 2) 实体与别名映射
        self.entities_set: set[str] = set()
        self.redirect_map: dict[str, str] = {}
        self.alias_to_eid: dict[str, str] = {}
        raw_merges: dict[str, str] = {}
        ent_rows = lconn.execute(
            "SELECT entity_id, canonical_name_cn, names_json, merged_into_entity_id FROM entities"
        ).fetchall()
        for eid, _cname, _names_raw, merged in ent_rows:
            eid_s = str(eid)
            self.entities_set.add(eid_s)
            if merged and str(merged) != eid_s:
                raw_merges[eid_s] = str(merged)
        for eid, cname, names_raw, _ in ent_rows:
            cur = str(eid)
            for _ in range(5):
                nxt = raw_merges.get(cur)
                if not nxt or nxt == cur:
                    break
                cur = nxt
            self.redirect_map[str(eid)] = cur
            self.alias_to_eid.setdefault(_norm_key(str(cname)), cur)
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                nobj = json.loads(str(names_raw or "{}"))
                if isinstance(nobj, dict):
                    for val in nobj.values():
                        if isinstance(val, str) and val.strip():
                            self.alias_to_eid.setdefault(_norm_key(val), cur)
        for al_txt, raw_eid in lconn.execute(
            "SELECT alias_text, entity_id FROM entity_aliases ORDER BY attested_count DESC"
        ).fetchall():
            canon = self.redirect_map.get(str(raw_eid), str(raw_eid))
            self.alias_to_eid.setdefault(_norm_key(str(al_txt)), canon)

        # 补充 config/entity_equivalences.yaml 中的跨作别名（如 Clukay / Klukai / HK416）
        eq_yaml = Path(__file__).resolve().parents[4] / "config" / "entity_equivalences.yaml"
        if eq_yaml.exists():
            with contextlib.suppress(Exception):
                eq_obj = yaml.safe_load(eq_yaml.read_text(encoding="utf-8")) or {}
                for grp in eq_obj.get("groups") or []:
                    ceid = str(grp.get("canonical_entity_id") or "")
                    canon = self.redirect_map.get(ceid, ceid)
                    if canon not in self.entities_set:
                        continue
                    for al in grp.get("extra_aliases") or []:
                        if isinstance(al, str) and al.strip():
                            self.alias_to_eid.setdefault(_norm_key(al), canon)

        # external_id_map 实体映射
        self.g2_book_to_eid: dict[str, str] = {}
        self.nc_key_to_eid: dict[str, str] = {}
        self.rc_key_to_eid: dict[str, str] = {}
        for src, ext_id, int_id in lconn.execute(
            "SELECT external_source, external_id, internal_id FROM external_id_map "
            "WHERE internal_table='entities'"
        ).fetchall():
            canon = self.redirect_map.get(str(int_id), str(int_id))
            if src == "elmo_dolls_g2":
                self.g2_book_to_eid[str(ext_id)] = canon
            elif src == "elmo_nc_dolls":
                self.nc_key_to_eid[str(ext_id).lower()] = canon
            elif src == "elmo_rc_dolls":
                self.rc_key_to_eid[str(ext_id).lower()] = canon

        # 3) 加载声明式手工补丁表 + Elmo 站内索引文件（全部安全降级）
        self.manual_anchors: dict[str, dict[str, Any]] = {}
        if self.manual_anchors_path.exists():
            with contextlib.suppress(Exception):
                ma_obj = yaml.safe_load(self.manual_anchors_path.read_text(encoding="utf-8")) or {}
                for entry in ma_obj.get("anchors") or []:
                    sa = str(entry.get("source_archive") or "").strip()
                    if sa:
                        self.manual_anchors[sa] = dict(entry)
        self._load_elmo_metadata()
        self._build_unique_long_alias_index(lconn)

    def _canonical_eid(self, raw_eid: str | None) -> str | None:
        if not raw_eid:
            return None
        return self.redirect_map.get(raw_eid, raw_eid)

    def _lookup_entity(self, *names: str) -> str | None:
        for nm in names:
            if not nm:
                continue
            nk = _norm_key(nm)
            if nk in self.alias_to_eid:
                return self.alias_to_eid[nk]
        return None

    def _load_elmo_metadata(self) -> None:
        # highres_cgs old -> new
        self.hrc_old_to_new: dict[str, str] = {}
        hrc_p = self.data_dir / "highres_cgs.json"
        if hrc_p.exists():
            hrc = json.loads(hrc_p.read_text(encoding="utf-8"))
            for x in hrc.get("images") or []:
                old_u = str(x.get("old") or "").split("?")[0].lstrip("/")
                new_u = str(x.get("new") or "").split("?")[0].lstrip("/")
                if old_u and new_u:
                    self.hrc_old_to_new[old_u] = new_u

        # gallery.js (img/bg, ncmedia/art/*)
        self.gal_by_u: dict[str, dict[str, Any]] = {}
        gal_p = self.data_dir / "gallery.js"
        if gal_p.exists():
            for it in _load_js_json(gal_p):
                u = str(it.get("u") or "").split("?")[0].lstrip("/")
                if u:
                    self.gal_by_u[u] = it

        # g1_story_gallery.js (/theater/img/g1/background/<name> -> crop 精确名及归一化 stem)
        self.g1_crop_by_name: dict[str, dict[str, Any]] = {}
        self.g1_story_gal_by_norm: dict[str, dict[str, Any]] = {}
        g1gal_p = self.data_dir / "g1_story_gallery.js"
        if g1gal_p.exists():
            for it in _load_js_json(g1gal_p):
                u = str(it.get("u") or "").split("?")[0].lstrip("/")
                if "theater/img/g1/background/" in u:
                    fname = Path(u).name
                    self.g1_crop_by_name[fname] = it
                    st_base = re.sub(r"[-_]crop$", "", Path(u).stem.lower())
                    st_norm = re.sub(r"[^a-z0-9]+", "", st_base)
                    if st_norm and st_norm not in self.g1_story_gal_by_norm:
                        self.g1_story_gal_by_norm[st_norm] = it

        # galtags.json (img/g1cg)
        self.galtags_by_u: dict[str, dict[str, Any]] = {}
        gt_p = self.data_dir / "feat" / "galtags.json"
        if gt_p.exists():
            gt = json.loads(gt_p.read_text(encoding="utf-8"))
            for u, val in (gt.get("byUrl") or {}).items():
                self.galtags_by_u[str(u).split("?")[0].lstrip("/")] = val

        # story_art.js & lib.js (book -> art + 英文活动名 slug 索引)
        self.art_to_books: dict[str, list[str]] = defaultdict(list)
        self.g1_en_slug_to_book: dict[str, str] = {}
        sa_p = self.data_dir / "story_art.js"
        if sa_p.exists():
            for bid, u in _load_js_json(sa_p).items():
                u0 = str(u).split("?")[0].lstrip("/")
                self.art_to_books[u0].append(str(bid))
        for lp in (
            self.data_dir / "lib.js",
            self.data_dir / "nc" / "lib_nc.js",
            self.data_dir / "rc" / "lib_rc.js",
        ):
            if lp.exists():
                for it in _load_js_json(lp):
                    u0 = str(it.get("art") or "").split("?")[0].lstrip("/")
                    bid = str(it.get("id") or "")
                    if u0 and bid and bid not in self.art_to_books[u0]:
                        self.art_to_books[u0].append(bid)
                    if lp.name == "lib.js" and bid.startswith(("g1-ep-", "g1-ev-", "g1-side-")):
                        titles = it.get("t") or []
                        en_title = str(titles[0] if titles else "").strip()
                        if en_title:
                            cleaned_en = re.sub(
                                r"^(?:EP\s*[\d.]+\s+|Operation\s+|The\s+|A\s+|\d+\s*-\s*)",
                                "",
                                en_title,
                                flags=re.IGNORECASE,
                            )
                            slug_compact = re.sub(r"[^a-z0-9]+", "", cleaned_en.lower())
                            slug_dash = re.sub(r"[^a-z0-9]+", "-", cleaned_en.lower()).strip("-")
                            if slug_compact:
                                self.g1_en_slug_to_book.setdefault(slug_compact, bid)
                            if slug_dash:
                                self.g1_en_slug_to_book.setdefault(slug_dash, bid)

        # boot-*.js (window.STORY_ART 补充映射)
        for bp in sorted(self.site_root.glob("boot-*.js")):
            raw = bp.read_text(encoding="utf-8", errors="ignore")
            if "window.STORY_ART=" in raw:
                with contextlib.suppress(Exception):
                    sa_obj = extract_first_json(raw, marker="window.STORY_ART=")
                    if isinstance(sa_obj, dict):
                        for bid, u in sa_obj.items():
                            u0 = str(u).split("?")[0].lstrip("/")
                            if u0 and str(bid) not in self.art_to_books[u0]:
                                self.art_to_books[u0].append(str(bid))
                break

        # cutscenes.js
        self.cutscene_by_u: dict[str, dict[str, Any]] = {}
        cs_p = self.data_dir / "cutscenes.js"
        if cs_p.exists():
            for it in _load_js_json(cs_p):
                u0 = str(it.get("p") or "").split("?")[0].lstrip("/")
                if u0:
                    self.cutscene_by_u[u0] = it

        # data/b/g2-*.js & data/b/nc-*/*.js 行级 sc 索引
        self.sc_line_refs: dict[str, list[tuple[str, int, int]]] = defaultdict(list)
        b_dir = self.data_dir / "b"
        if b_dir.is_dir():
            for bf in sorted(b_dir.glob("g2-*.js")):
                bid = bf.stem
                with contextlib.suppress(Exception):
                    bobj = _load_js_json(bf)
                    for ci, ch in enumerate(bobj.get("ch") or []):
                        sc = ch.get("sc")
                        if isinstance(sc, dict):
                            for li_str, ref in sc.items():
                                u0 = str(ref).split("?")[0].lstrip("/")
                                u0 = self.hrc_old_to_new.get(u0, u0)
                                with contextlib.suppress(ValueError):
                                    self.sc_line_refs[u0].append((bid, ci, int(li_str)))
            for bf in sorted(b_dir.glob("nc-*/*.js")):
                bid = bf.parent.name
                with contextlib.suppress(ValueError):
                    ci = int(bf.stem)
                with contextlib.suppress(Exception):
                    pobj = _load_js_json(bf)
                    sc = pobj.get("sc")
                    if isinstance(sc, dict):
                        for li_str, ref in sc.items():
                            u0 = str(ref).split("?")[0].lstrip("/")
                            with contextlib.suppress(ValueError):
                                self.sc_line_refs[u0].append((bid, ci, int(li_str)))

        # dolls.js + doll_portraits.js
        self.g1_doll_by_no: dict[str, dict[str, Any]] = {}
        self.g2_doll_by_stem: dict[str, dict[str, Any]] = {}
        dolls_p = self.data_dir / "dolls.js"
        if dolls_p.exists():
            dobj = _load_js_json(dolls_p)
            for item in dobj.get("g1") or []:
                no_str = str(item.get("no") or "")
                img_u = str(item.get("i") or "").split("?")[0].lstrip("/")
                stem = Path(img_u).stem if img_u else no_str
                if stem:
                    self.g1_doll_by_no[stem] = item
                if no_str:
                    self.g1_doll_by_no.setdefault(no_str, item)
            for item in dobj.get("g2") or []:
                img_u = str(item.get("i") or "").split("?")[0].lstrip("/")
                if img_u:
                    self.g2_doll_by_stem[Path(img_u).stem.lower()] = item
                book = str(item.get("book") or "")
                if book.startswith("g2-doll-"):
                    self.g2_doll_by_stem.setdefault(book[len("g2-doll-") :].lower(), item)

        self.g2_portrait_by_u: dict[str, str] = {}
        dp_p = self.data_dir / "doll_portraits.js"
        if dp_p.exists():
            for book_id, info in _load_js_json(dp_p).items():
                full_u = str(info.get("full") or "").split("?")[0].lstrip("/")
                if full_u:
                    self.g2_portrait_by_u[full_u] = str(book_id)

        # skins (g1/g2/nc)
        self.g1_skin_by_img: dict[str, tuple[str, dict[str, Any]]] = {}
        g1s_p = self.data_dir / "g1_skins.js"
        if g1s_p.exists():
            for g1_no, arr in _load_js_json(g1s_p).items():
                for it in arr or []:
                    u0 = str(it.get("img") or "").split("?")[0].lstrip("/")
                    if u0:
                        self.g1_skin_by_img[u0] = (str(g1_no), it)

        self.g2_skin_by_img: dict[str, tuple[str, dict[str, Any]]] = {}
        g2s_p = self.data_dir / "g2_skins.js"
        if g2s_p.exists():
            for doll_cn, arr in _load_js_json(g2s_p).items():
                for it in arr or []:
                    u0 = str(it.get("img") or "").split("?")[0].lstrip("/")
                    if u0:
                        self.g2_skin_by_img[u0] = (str(doll_cn), it)

        self.nc_skin_by_img: dict[str, tuple[str, dict[str, Any]]] = {}
        ncs_p = self.data_dir / "nc_skins.js"
        if ncs_p.exists():
            for nc_key, arr in _load_js_json(ncs_p).items():
                for it in arr or []:
                    u0 = str(it.get("img") or "").split("?")[0].lstrip("/")
                    if u0:
                        self.nc_skin_by_img[u0] = (str(nc_key).lower(), it)

        # g1_client_extras.js (fairies / squads)
        self.fairy_by_code: dict[str, dict[str, Any]] = {}
        self.squad_by_code: dict[str, dict[str, Any]] = {}
        ex_p = self.data_dir / "g1_client_extras.js"
        if ex_p.exists():
            ex = _load_js_json(ex_p)
            for f in ex.get("fairies") or []:
                code = str(f.get("code") or "").strip().lower()
                if code:
                    self.fairy_by_code[code] = f
            for sq in ex.get("squads") or []:
                # squad image names use squad_2B14 / squad_AGS30 / squad_BGM71 / squad_AT4 etc.
                names = sq.get("n") or []
                for nm in names:
                    key = re.sub(r"[^a-z0-9]+", "", str(nm).lower())
                    if key:
                        self.squad_by_code[key] = sq

        # heads (heads.js + relgraph_heads*.json + relgraph.js)
        self.head_to_names: dict[str, list[str]] = defaultdict(list)
        self.head_to_nc_key: dict[str, str] = {}
        hp_js = self.data_dir / "heads.js"
        if hp_js.exists():
            for nm, u in _load_js_json(hp_js).items():
                u0 = str(u).split("?")[0].lstrip("/")
                self.head_to_names[u0].append(str(nm))
        for rf in ("relgraph_heads.json", "relgraph_heads_g2.json", "relgraph_heads_nc.json"):
            rp = self.data_dir / rf
            if rp.exists():
                for nm, u in json.loads(rp.read_text(encoding="utf-8")).items():
                    u0 = str(u).split("?")[0].lstrip("/")
                    self.head_to_names[u0].append(str(nm))
        rg_p = self.data_dir / "relgraph.js"
        if rg_p.exists():
            rg_obj = _load_js_json(rg_p)
            for gk in ("gfl2", "gfl1", "nc"):
                for node in (rg_obj.get(gk) or {}).get("nodes") or []:
                    u0 = str(node.get("i") or "").split("?")[0].lstrip("/")
                    if not u0.startswith("img/head/"):
                        continue
                    kname = str(node.get("k") or "").strip()
                    if kname:
                        self.head_to_names[u0].append(kname)
                    for nm in node.get("n") or []:
                        if isinstance(nm, str) and nm.strip():
                            self.head_to_names[u0].append(nm.strip())
                    if gk == "nc" and node.get("d"):
                        self.head_to_nc_key[u0] = str(node["d"]).strip().lower()

        # chars.js 多语种角色名列表（为实体子串匹配补充英/日/韩外文别名）
        self.chars_js_entries: list[dict[str, Any]] = []
        chars_p = self.data_dir / "chars.js"
        if chars_p.exists():
            with contextlib.suppress(Exception):
                parsed = _load_js_json(chars_p)
                if isinstance(parsed, list):
                    self.chars_js_entries = parsed

    def _build_unique_long_alias_index(self, lconn: sqlite3.Connection) -> None:
        """构建高信噪比唯一长英文别名表（length >= 4），防止短词误撞无关人物。"""
        alias_eids: dict[str, set[str]] = defaultdict(set)

        def _reg(raw_al: str, eid: str) -> None:
            canon = self._canonical_eid(eid)
            if not canon or canon not in self.entities_set:
                return
            al_s = raw_al.strip()
            if not al_s or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_\-\s]*", al_s):
                return
            comp = re.sub(r"[^a-z0-9]+", "", al_s.lower())
            if len(comp) < 4 or comp in _ALIAS_MATCH_STOPWORDS:
                return
            alias_eids[comp].add(canon)

        for eid, cname, names_raw, _ in lconn.execute(
            "SELECT entity_id, canonical_name_cn, names_json, merged_into_entity_id FROM entities"
        ).fetchall():
            eid_s = str(eid)
            _reg(str(cname or ""), eid_s)
            with contextlib.suppress(json.JSONDecodeError, TypeError):
                nobj = json.loads(str(names_raw or "{}"))
                if isinstance(nobj, dict):
                    for v in nobj.values():
                        if isinstance(v, str):
                            _reg(v, eid_s)

        for al_txt, raw_eid in lconn.execute(
            "SELECT alias_text, entity_id FROM entity_aliases"
        ).fetchall():
            _reg(str(al_txt or ""), str(raw_eid))

        for ch in self.chars_js_entries:
            k_name = str(ch.get("k") or "").strip()
            names = [
                str(x).strip()
                for x in (ch.get("n") or [])
                if isinstance(x, str) and x.strip()
            ]
            eid = self._lookup_entity(k_name, *names)
            if eid:
                for nm in (k_name, *names):
                    _reg(nm, eid)

        for dkey, d_obj in self.g2_doll_by_stem.items():
            book = str(d_obj.get("book") or "")
            eid = self.g2_book_to_eid.get(book) or self._lookup_entity(
                str(d_obj.get("k") or ""), *(d_obj.get("n") or [])
            )
            if eid:
                _reg(dkey, eid)
                for nm in d_obj.get("n") or []:
                    if isinstance(nm, str):
                        _reg(nm, eid)

        for sp_key, cn_target in ASSET_SPELLING_ALIASES.items():
            eid = self._lookup_entity(cn_target, sp_key)
            if eid:
                comp = re.sub(r"[^a-z0-9]+", "", sp_key.lower())
                if len(comp) >= 4:
                    alias_eids[comp] = {eid}

        self.unique_long_alias_to_eid: dict[str, str] = {
            comp: next(iter(eids)) for comp, eids in alias_eids.items() if len(eids) == 1
        }
        self._sorted_sub_aliases: tuple[str, ...] = tuple(
            sorted((k for k in self.unique_long_alias_to_eid if len(k) >= 5), key=len, reverse=True)
        )

    def _match_entities_from_stem(self, stem: str) -> list[str]:
        """按词边界分词与长英文别名子串对文件名词干进行确定性实体补全。"""
        matched: list[str] = []
        split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", stem)
        tokens = [t.lower() for t in re.split(r"[^a-zA-Z0-9]+", split_camel) if t]
        for tok in tokens:
            if tok in _ALIAS_MATCH_STOPWORDS:
                continue
            eid = self.unique_long_alias_to_eid.get(tok)
            if not eid and tok in ASSET_SPELLING_ALIASES:
                eid = self._lookup_entity(ASSET_SPELLING_ALIASES[tok])
            if eid and eid not in matched:
                matched.append(eid)
        if matched:
            return matched

        comp_stem = re.sub(r"[^a-z0-9]+", "", stem.lower())
        for sub_al in self._sorted_sub_aliases:
            if sub_al in comp_stem:
                eid = self.unique_long_alias_to_eid[sub_al]
                if eid not in matched:
                    matched.append(eid)
                break
        return matched

    def _add_coord(
        self,
        book_id: str,
        ci: int | None,
        li: int | None,
        doc_ids: list[str],
        sec_ids: list[str],
        rec_ids: list[str],
    ) -> None:
        did = self.book_to_doc.get(book_id) or self.book_to_doc.get(book_id.lower())
        if not did:
            return
        if did not in doc_ids:
            doc_ids.append(did)
        sid = self.sec_by_doc_ci.get((did, ci)) if ci is not None else self.doc_first_sec.get(did)
        if sid:
            if sid not in sec_ids:
                sec_ids.append(sid)
            rid = (
                self.unit_by_sec_ord.get((sid, li + 1))
                if li is not None
                else self.sec_first_unit.get(sid)
            )
            if not rid:
                rid = self.sec_first_unit.get(sid)
            if rid and rid not in rec_ids:
                rec_ids.append(rid)

    def _add_doc_only(self, book_id: str, doc_ids: list[str]) -> None:
        """仅确定性归属到文档层级（不伪造具体 section/record 锚点）。"""
        did = self.book_to_doc.get(book_id) or self.book_to_doc.get(book_id.lower())
        if did and did not in doc_ids:
            doc_ids.append(did)

    def resolve_item(self, item: ApprovedMediaItem) -> dict[str, Any]:
        """返回该资产的双轨确定性绑定字段。"""
        doc_ids: list[str] = []
        sec_ids: list[str] = []
        rec_ids: list[str] = []
        entity_ids: list[str] = []
        caption_parts: list[str] = []
        srel = item.site_rel
        stem = Path(item.source_archive).stem

        # --- A. 行级/图库 CG 与场景背景 ---
        if srel.startswith(("img/bg/", "ncmedia/art/")):
            for bid, ci, li in self.sc_line_refs.get(srel, []):
                self._add_coord(bid, ci, li, doc_ids, sec_ids, rec_ids)
            gal_it = self.gal_by_u.get(srel)
            if gal_it:
                if gal_it.get("t"):
                    caption_parts.append(str(gal_it["t"]))
                for u in gal_it.get("uses") or []:
                    self._add_coord(
                        str(u.get("b") or ""),
                        u.get("ci"),
                        u.get("li"),
                        doc_ids,
                        sec_ids,
                        rec_ids,
                    )
            if not doc_ids:
                for did, sid in self.cg_stem_to_secs.get(_norm_cg_stem(stem), []):
                    if did not in doc_ids:
                        doc_ids.append(did)
                    if sid not in sec_ids:
                        sec_ids.append(sid)
                    rid = self.sec_first_unit.get(sid)
                    if rid and rid not in rec_ids:
                        rec_ids.append(rid)

        elif srel.startswith("theater/img/g1/crop/"):
            g1_it = self.g1_crop_by_name.get(Path(srel).name)
            if g1_it:
                if g1_it.get("t"):
                    caption_parts.append(str(g1_it["t"]))
                for u in g1_it.get("uses") or []:
                    self._add_coord(
                        str(u.get("b") or ""),
                        u.get("ci"),
                        u.get("li"),
                        doc_ids,
                        sec_ids,
                        rec_ids,
                    )

        elif srel.startswith("img/g1cg/"):
            gal_it = self.gal_by_u.get(srel)
            if gal_it and gal_it.get("t"):
                caption_parts.append(str(gal_it["t"]))
            gt_it = self.galtags_by_u.get(srel)
            if gt_it:
                for bid in gt_it.get("b") or []:
                    self._add_coord(str(bid), 0, None, doc_ids, sec_ids, rec_ids)
                for c_pair in gt_it.get("c") or []:
                    if isinstance(c_pair, list) and c_pair:
                        eid = self._lookup_entity(str(c_pair[0]))
                        if eid and eid not in entity_ids:
                            entity_ids.append(eid)
            # 若命中 g1_story_gallery.js 归一化 stem（如 202407-*-crop），补全精确行级锚点
            sg_norm = re.sub(r"[^a-z0-9]+", "", re.sub(r"[-_]crop$", "", stem.lower()))
            sg_it = self.g1_story_gal_by_norm.get(sg_norm)
            if sg_it:
                if sg_it.get("t"):
                    caption_parts.append(str(sg_it["t"]))
                for u in sg_it.get("uses") or []:
                    self._add_coord(
                        str(u.get("b") or ""),
                        u.get("ci"),
                        u.get("li"),
                        doc_ids,
                        sec_ids,
                        rec_ids,
                    )
            # 未直接绑章时，按前缀 slug / 章节号 / gallery 英文活动标题归属 doc_id
            if not doc_ids:
                low_stem = stem.lower()
                m_ch = re.match(r"^(?:bg-story|story-chapter)-(\d+)(?:[-_e]|$)", low_stem)
                if m_ch:
                    self._add_doc_only(f"g1-ep-{m_ch.group(1)}", doc_ids)
                if not doc_ids:
                    for pref in _G1CG_PREFIXES_SORTED:
                        if low_stem == pref or low_stem.startswith(f"{pref}-"):
                            for bid in G1CG_PREFIX_TO_BOOKS[pref]:
                                self._add_doc_only(bid, doc_ids)
                            if pref == "bg-ak-15-mod":
                                eid = self._lookup_entity("AK-15")
                                if eid and eid not in entity_ids:
                                    entity_ids.append(eid)
                            break
                if not doc_ids and gal_it and gal_it.get("t"):
                    t_clean = re.sub(r"[\s\-_]+\d+[a-z]?$", "", str(gal_it["t"]).strip())
                    t_compact = re.sub(r"[^a-z0-9]+", "", t_clean.lower())
                    matched_bid = self.g1_en_slug_to_book.get(t_compact)
                    if matched_bid:
                        self._add_doc_only(matched_bid, doc_ids)

        elif srel.startswith("img/g2cg/"):
            gal_it = self.gal_by_u.get(srel)
            if gal_it and gal_it.get("t"):
                caption_parts.append(str(gal_it["t"]))
            stem_cands = [_norm_cg_stem(stem)]
            base_var = re.sub(
                r"-(?:appear|change|disappear|anxious|crying|female|male|singing|\d+)$",
                "",
                stem.lower(),
            )
            base_var = re.sub(r"-(?:female|male)$", "", base_var)
            if _norm_cg_stem(base_var) not in stem_cands:
                stem_cands.append(_norm_cg_stem(base_var))
            for sc_key in stem_cands:
                for did, sid in self.cg_stem_to_secs.get(sc_key, []):
                    if did not in doc_ids:
                        doc_ids.append(did)
                    if sid not in sec_ids:
                        sec_ids.append(sid)
                    rid = self.sec_first_unit.get(sid)
                    if rid and rid not in rec_ids:
                        rec_ids.append(rid)
                if doc_ids:
                    break
            m_per = re.match(r"^([a-z0-9]+?)(?:per)?cg[-_]", stem.lower())
            if m_per:
                dkey = m_per.group(1)
                doll_item = self.g2_doll_by_stem.get(dkey)
                if doll_item:
                    book = str(doll_item.get("book") or "")
                    eid = self.g2_book_to_eid.get(book) or self._lookup_entity(
                        str(doll_item.get("k") or ""), *(doll_item.get("n") or [])
                    )
                    if eid and eid not in entity_ids:
                        entity_ids.append(eid)
                    if eid:
                        for did, deid in self.g2_doll_doc_ent.items():
                            if deid == eid and did not in doc_ids:
                                doc_ids.append(did)
                                break
                    if book and f"gfl2:doll:{_slugify(book[8:])}" in self.docs:
                        did_d = f"gfl2:doll:{_slugify(book[8:])}"
                        if did_d not in doc_ids:
                            doc_ids.append(did_d)

        # --- B. 章节封面、过场与 seo_cover ---
        elif srel.startswith(("img/story/", "img/story/theme/")):
            for bid in self.art_to_books.get(srel, []):
                self._add_coord(bid, 0, None, doc_ids, sec_ids, rec_ids)
            if not doc_ids:
                self._add_coord(stem, 0, None, doc_ids, sec_ids, rec_ids)
            if not doc_ids:
                low_s = stem.lower()
                # 支持双连字符负数活动封面与 g2-event-*（仅在唯一匹配时绑定）
                m_g1ev = re.match(r"^(g1-ev--\d+)-", low_s)
                if m_g1ev:
                    pref = f"gfl1:event:{m_g1ev.group(1)}"
                    cands_doc = [d for d in self.docs if d.startswith(pref)]
                    if len(cands_doc) == 1:
                        doc_ids.append(cands_doc[0])
                elif low_s.startswith("g2-event-"):
                    for cand_d in (f"gfl2:event:{low_s}", f"gfl2:main:{low_s}"):
                        if cand_d in self.docs and cand_d not in doc_ids:
                            doc_ids.append(cand_d)
                            break
            m_bp = re.match(r"^Img_(?:BattlePreviewPic|Branch)_([A-Za-z0-9]+)", stem)
            if m_bp:
                dkey = m_bp.group(1).lower()
                doll_item = self.g2_doll_by_stem.get(dkey)
                eid: str | None = None
                cn_label = m_bp.group(1)
                if doll_item:
                    eid = self.g2_book_to_eid.get(str(doll_item.get("book") or ""))
                    cn_label = str(doll_item.get("k") or cn_label)
                if not eid and dkey in ASSET_SPELLING_ALIASES:
                    cn_label = ASSET_SPELLING_ALIASES[dkey]
                    eid = self._lookup_entity(cn_label, dkey)
                if not eid:
                    eid = self._lookup_entity(dkey)
                if eid and eid not in entity_ids:
                    entity_ids.append(eid)
                kind_lbl = "分支剧情" if stem.startswith("Img_Branch_") else "战斗预览"
                caption_parts.append(f"{kind_lbl}：{cn_label}")

        elif srel.startswith("img/cutscene/"):
            cs_it = self.cutscene_by_u.get(srel)
            if cs_it:
                bt = cs_it.get("bt") or []
                bt_cn = str(bt[1] if len(bt) > 1 and bt[1] else (bt[0] if bt else stem))
                caption_parts.append(bt_cn)
                bid = str(cs_it.get("b") or "").strip()
                if bid:
                    ch_num = cs_it.get("ch")
                    ci_val = int(ch_num) - 1 if isinstance(ch_num, int) and ch_num > 0 else 0
                    self._add_coord(bid, max(0, ci_val), None, doc_ids, sec_ids, rec_ids)
                if cs_it.get("kind") == "gacha":
                    eid = self._lookup_entity(bt_cn, str(bt[0] if bt else ""))
                    if not eid:
                        m_g = re.match(r"^gacha_([A-Za-z0-9]+?)(?:SSR|SR|R)\d*", stem)
                        if m_g and m_g.group(1).lower() in self.g2_doll_by_stem:
                            book = str(self.g2_doll_by_stem[m_g.group(1).lower()].get("book") or "")
                            eid = self.g2_book_to_eid.get(book)
                    if eid and eid not in entity_ids:
                        entity_ids.append(eid)

        elif srel.startswith("img/seo_cover/"):
            low = stem.lower()
            if low.startswith("rc_"):
                rc_stem = low[3:]
                for did, sid in self.rc_cg_stem_to_secs.get(rc_stem, []):
                    if did not in doc_ids:
                        doc_ids.append(did)
                    if sid not in sec_ids:
                        sec_ids.append(sid)
                    rid = self.sec_first_unit.get(sid)
                    if rid and rid not in rec_ids:
                        rec_ids.append(rid)
                caption_parts.append(f"《逆向坍塌》CG：{stem}")
            elif low.startswith("rcp_"):
                rcp_core = low[4:]
                # 精确剥离常见 _drawing / _1_drawing / _collect_halfdrawing_1 后缀
                cand = re.sub(r"(_collect_halfdrawing_\d+|_1_drawing|_drawing)$", "", rcp_core)
                rc_key = RCP_TO_RC_DOLL_KEY.get(cand, cand)
                eid = self.rc_key_to_eid.get(rc_key) or self._lookup_entity(rc_key, cand)
                if eid:
                    entity_ids.append(eid)
                if "rc:codex:main" in self.docs:
                    doc_ids.append("rc:codex:main")
                    if "rc:codex:main:units" in self.sec_first_unit:
                        sec_ids.append("rc:codex:main:units")
                        rec_ids.append(self.sec_first_unit["rc:codex:main:units"])
                caption_parts.append(f"《逆向坍塌》人物/档案立绘：{stem}")
            elif low.startswith("nc_"):
                cand_bid = stem.replace("_", "-")
                self._add_coord(cand_bid, 0, None, doc_ids, sec_ids, rec_ids)
                if not doc_ids:
                    # 保留最后一个 _ 后缀段（如 nc_collab_23sg_prologue -> nc-collab-23sg_prologue）
                    parts = stem.split("_", 2)
                    if len(parts) == 3:
                        self._add_coord(
                            f"{parts[0]}-{parts[1]}-{parts[2]}", 0, None, doc_ids, sec_ids, rec_ids
                        )
                caption_parts.append(f"《云图计划》活动封面：{stem}")

        # --- C. 换装插画 ---
        elif srel.startswith("img/skin/"):
            pair = self.g1_skin_by_img.get(srel)
            if pair:
                g1_no, s_obj = pair
                skin_id = str(s_obj.get("id") or stem)
                s_names = s_obj.get("n") or []
                caption_parts.append(
                    str(s_names[1] if len(s_names) > 1 else (s_names[0] if s_names else skin_id))
                )
                # 绑定 gfl1:voice:skins 精确语音行
                for did, sid, rid in self.skin_voice_units.get(skin_id, []):
                    if did not in doc_ids:
                        doc_ids.append(did)
                    if sid not in sec_ids:
                        sec_ids.append(sid)
                    if rid not in rec_ids:
                        rec_ids.append(rid)
                # 若皮肤带剧情 (g1-side-skin)
                story_ref = s_obj.get("story")
                if isinstance(story_ref, dict) and story_ref.get("book"):
                    self._add_coord(
                        str(story_ref["book"]),
                        story_ref.get("ci"),
                        None,
                        doc_ids,
                        sec_ids,
                        rec_ids,
                    )
                doll_did = f"gfl1:doll:{g1_no}"
                if doll_did in self.docs and doll_did not in doc_ids:
                    doc_ids.append(doll_did)
                eid = self.g1_doll_doc_ent.get(doll_did)
                if eid:
                    entity_ids.append(eid)

        elif srel.startswith("img/skin2/"):
            pair = self.g2_skin_by_img.get(srel)
            if pair:
                doll_cn, s_obj = pair
                s_names = s_obj.get("n") or []
                skin_title = str(
                    s_names[1] if len(s_names) > 1 else (s_names[0] if s_names else stem)
                )
                caption_parts.append(f"{doll_cn} - {skin_title}")
                eid = self._lookup_entity(doll_cn)
                if eid:
                    entity_ids.append(eid)
                # 关联 gfl2 档案与语音章节
                dkey = _slugify(doll_cn)
                for cand_did, cand_sid in (
                    (f"gfl2:doll:{dkey}", f"gfl2:doll:{dkey}:ch000"),
                    ("gfl2:voice:dolls", f"gfl2:voice:dolls:{dkey}"),
                ):
                    if cand_did in self.docs and cand_did not in doc_ids:
                        doc_ids.append(cand_did)
                    if cand_sid in self.sec_first_unit:
                        sec_ids.append(cand_sid)
                        rec_ids.append(self.sec_first_unit[cand_sid])
                if not doc_ids and eid:
                    for did, deid in self.g2_doll_doc_ent.items():
                        if deid == eid:
                            doc_ids.append(did)
                            sid0 = self.doc_first_sec.get(did)
                            if sid0:
                                sec_ids.append(sid0)
                                rid0 = self.sec_first_unit.get(sid0)
                                if rid0:
                                    rec_ids.append(rid0)
                            break

        elif srel.startswith("img/skin3/"):
            pair = self.nc_skin_by_img.get(srel)
            if pair:
                nc_key, s_obj = pair
                s_names = s_obj.get("n") or []
                skin_title = str(
                    s_names[1] if len(s_names) > 1 else (s_names[0] if s_names else stem)
                )
                caption_parts.append(f"{nc_key} - {skin_title}")
                eid = self.nc_key_to_eid.get(nc_key) or self._lookup_entity(nc_key)
                nc_did = f"nc:doll:{_slugify(nc_key)}"
                if nc_did in self.docs:
                    doc_ids.append(nc_did)
                    sid0 = self.doc_first_sec.get(nc_did)
                    if sid0:
                        sec_ids.append(sid0)
                        rid0 = self.sec_first_unit.get(sid0)
                        if rid0:
                            rec_ids.append(rid0)
                    if not eid:
                        eid = self.nc_doll_doc_ent.get(nc_did)
                v_sec = f"nc:voice:dolls:{_slugify(nc_key)}"
                if v_sec in self.sec_first_unit:
                    if "nc:voice:dolls" not in doc_ids:
                        doc_ids.append("nc:voice:dolls")
                    sec_ids.append(v_sec)
                    rec_ids.append(self.sec_first_unit[v_sec])
                if eid:
                    entity_ids.append(eid)

        # --- D. 立绘、头像与辅助作战单位 ---
        elif srel.startswith("img/doll/"):
            doll_did = f"gfl1:doll:{_slugify(stem)}"
            if doll_did in self.docs:
                doc_ids.append(doll_did)
                sid0 = self.doc_first_sec.get(doll_did)
                if sid0:
                    sec_ids.append(sid0)
                    rid0 = self.sec_first_unit.get(sid0)
                    if rid0:
                        rec_ids.append(rid0)
            eid = self.g1_doll_doc_ent.get(doll_did)
            d_obj = self.g1_doll_by_no.get(stem)
            if d_obj:
                names = d_obj.get("n") or []
                caption_parts.append(str(names[1] if len(names) > 1 else d_obj.get("k") or stem))
                if not eid:
                    eid = self._lookup_entity(str(d_obj.get("k") or ""), *names)
            if eid:
                entity_ids.append(eid)

        elif srel.startswith("img/portrait/"):
            book = self.g2_portrait_by_u.get(srel, "")
            eid = self.g2_book_to_eid.get(book) if book else None
            d_obj = self.g2_doll_by_stem.get(stem.lower())
            if d_obj:
                names = d_obj.get("n") or []
                caption_parts.append(str(names[1] if len(names) > 1 else d_obj.get("k") or stem))
                if not book:
                    book = str(d_obj.get("book") or "")
                if not eid:
                    eid = self.g2_book_to_eid.get(book) or self._lookup_entity(
                        str(d_obj.get("k") or ""), *names
                    )
            if eid:
                entity_ids.append(eid)
                for did, deid in self.g2_doll_doc_ent.items():
                    if deid == eid:
                        doc_ids.append(did)
                        sid0 = self.doc_first_sec.get(did)
                        if sid0:
                            sec_ids.append(sid0)
                            rid0 = self.sec_first_unit.get(sid0)
                            if rid0:
                                rec_ids.append(rid0)
                        break

        elif srel.startswith("heights/art/"):
            if stem.startswith("Commander"):
                eid = self._lookup_entity("指挥官") or (
                    "person:zhihui" if "person:zhihui" in self.entities_set else None
                )
                caption_parts.append(f"指挥官全身立绘（{stem}）")
            else:
                eid = self._lookup_entity("海伦娜", stem)
                caption_parts.append(f"海伦娜全身立绘（{stem}）")
            if eid:
                entity_ids.append(eid)

        elif srel.startswith("img/nc-portrait/full/"):
            nc_key = stem.lower()
            nc_did = f"nc:doll:{_slugify(nc_key)}"
            eid = self.nc_key_to_eid.get(nc_key)
            if nc_did in self.docs:
                doc_ids.append(nc_did)
                sid0 = self.doc_first_sec.get(nc_did)
                if sid0:
                    sec_ids.append(sid0)
                    rid0 = self.sec_first_unit.get(sid0)
                    if rid0:
                        rec_ids.append(rid0)
                if not eid:
                    eid = self.nc_doll_doc_ent.get(nc_did)
                caption_parts.append(self.docs[nc_did][2])
            if not eid:
                eid = self._lookup_entity(nc_key)
            if eid:
                entity_ids.append(eid)

        elif srel.startswith("img/aux/"):
            if stem.startswith("fairy_"):
                f_code = stem[len("fairy_") :].lower()
                f_obj = self.fairy_by_code.get(f_code)
                if f_obj:
                    fid = str(f_obj.get("id"))
                    f_names = f_obj.get("n") or []
                    caption_parts.append(str(f_names[0] if f_names else stem))
                    ex_u = self.extras_units.get(f"fairy:{fid}")
                    if ex_u:
                        doc_ids.append(ex_u[0])
                        sec_ids.append(ex_u[1])
                        rec_ids.append(ex_u[2])
                    eid = self._lookup_entity(*f_names, f_code)
                    if eid:
                        entity_ids.append(eid)
            elif stem.startswith("squad_"):
                sq_key = re.sub(r"[^a-z0-9]+", "", stem[len("squad_") :].lower())
                sq_obj = self.squad_by_code.get(sq_key)
                if not sq_obj and sq_key == "tow":
                    sq_obj = self.squad_by_code.get("bgm71")
                if sq_obj:
                    sid_n = str(sq_obj.get("id"))
                    sq_names = sq_obj.get("n") or []
                    caption_parts.append(f"重装部队：{sq_names[0] if sq_names else stem}")
                    ex_u = self.extras_units.get(f"squad:{sid_n}")
                    if ex_u:
                        doc_ids.append(ex_u[0])
                        sec_ids.append(ex_u[1])
                        rec_ids.append(ex_u[2])
                    eid = self._lookup_entity(*sq_names, sq_key)
                    if eid:
                        entity_ids.append(eid)
                elif sq_key == "tow":
                    eid = self._lookup_entity("BGM-71", "TOW")
                    if eid:
                        entity_ids.append(eid)
                    caption_parts.append("重装部队：BGM-71 (TOW)")

        elif srel.startswith("img/head/"):
            cands = list(self.head_to_names.get(srel, []))
            nc_k = self.head_to_nc_key.get(srel)
            if srel.startswith("img/head/nc/") and not nc_k:
                nc_k = stem.lower()
            eid: str | None = None
            if nc_k:
                eid = self.nc_key_to_eid.get(nc_k)
            if not eid and cands:
                eid = self._lookup_entity(*cands)
            if not eid:
                # 对前缀/稀有度变体（如 NeuralCloud_Clukay / Dynamic_Klukay_01 / AlvaSSR）解析实体
                low_stem = stem.lower()
                if low_stem.startswith(("player0", "player_female", "player_male")):
                    eid = self._lookup_entity("指挥官")
                elif srel.startswith("img/head/g1/") and re.match(r"^d\d+$", low_stem):
                    g1_did = f"gfl1:doll:{low_stem[1:]}"
                    eid = self.g1_doll_doc_ent.get(g1_did)
                    if not eid:
                        d_obj = self.g1_doll_by_no.get(low_stem[1:])
                        if d_obj:
                            eid = self._lookup_entity(
                                str(d_obj.get("k") or ""), *(d_obj.get("n") or [])
                            )
                if not eid:
                    stripped = re.sub(
                        r"^(?:NeuralCloud|Dynamic|KittyCafe|CHA)_", "", stem, flags=re.IGNORECASE
                    )
                    stripped = re.sub(
                        r"(?:_Boss|_entropy|_\d+|SSR|SR|R)$", "", stripped, flags=re.IGNORECASE
                    )
                    cand_stem = re.sub(r"^(?:cha_|npc_)", "", stripped, flags=re.IGNORECASE)
                    cand_stem = re.sub(
                        r"(_npc|_kid|_mask|_wings|_weapon\d*|_b\d+|_w\d+|_\d+|_sp)+$",
                        "",
                        cand_stem,
                        flags=re.IGNORECASE,
                    )
                    if low_stem.startswith("sopposrr"):
                        cand_stem = "Soppo"
                    mapped_vars = [
                        HEAD_VARIANT_ALIASES[v.lower()]
                        for v in (low_stem, stripped, cand_stem)
                        if v.lower() in HEAD_VARIANT_ALIASES
                    ]
                    if cand_stem.lower() in self.nc_key_to_eid:
                        eid = self.nc_key_to_eid[cand_stem.lower()]
                    if not eid:
                        eid = self._lookup_entity(stripped, cand_stem, *mapped_vars)
            if eid:
                entity_ids.append(eid)
            if cands:
                caption_parts.append(cands[0])

        # 通用长英文别名子串/词干补全（覆盖未建元数据表的孤儿插画、个人 CG 与 NPC 头像）
        if not entity_ids and srel.startswith(
            (
                "img/g2cg/",
                "img/g1cg/",
                "img/story/",
                "img/story/theme/",
                "img/aux/",
                "img/cutscene/",
                "img/head/",
            )
        ):
            for sub_eid in self._match_entities_from_stem(stem):
                if sub_eid not in entity_ids:
                    entity_ids.append(sub_eid)
            # 若通过子串命中 GFL2 个人 CG（如 charolicpercg-*），顺带归属 gfl2:doll:* 文档
            if (
                srel.startswith("img/g2cg/")
                and not doc_ids
                and entity_ids
                and re.search(r"^(?!bg-none)[a-z0-9]+?(?:per)?cg[-_]", stem.lower())
            ):
                for did, deid in self.g2_doll_doc_ent.items():
                    if self._canonical_eid(deid) == self._canonical_eid(entity_ids[0]):
                        doc_ids.append(did)
                        break

        # 声明式手工补丁表（config/media_manual_anchors.yaml）最高确定性覆盖/补齐
        anchor_source: str | None = None
        role_override: str | None = None
        manual_entry = self.manual_anchors.get(item.source_archive)
        if manual_entry:
            anchor_source = "manual_yaml"
            for mdid in manual_entry.get("doc_ids") or []:
                mdid_s = str(mdid).strip()
                if mdid_s and mdid_s in self.docs and mdid_s not in doc_ids:
                    doc_ids.append(mdid_s)
            for meid in manual_entry.get("entity_ids") or []:
                meid_s = self._canonical_eid(str(meid).strip())
                if meid_s and meid_s in self.entities_set and meid_s not in entity_ids:
                    entity_ids.append(meid_s)
            for mname in manual_entry.get("entity_names") or []:
                meid_s = self._lookup_entity(str(mname).strip())
                if meid_s and meid_s not in entity_ids:
                    entity_ids.append(meid_s)
            if manual_entry.get("asset_role"):
                role_override = str(manual_entry["asset_role"]).strip()
            if manual_entry.get("paired_caption"):
                caption_parts.insert(0, str(manual_entry["paired_caption"]).strip())

        eid_primary = self._canonical_eid(entity_ids[0]) if entity_ids else None
        clean_eids = []
        for e in entity_ids:
            ce = self._canonical_eid(e)
            if ce and ce not in clean_eids:
                clean_eids.append(ce)

        default_cap, prio = _extract_unit_caption_and_id(item)
        caption = " | ".join(dict.fromkeys(p for p in caption_parts if p)) or default_cap
        return {
            "doc_ids": doc_ids,
            "section_ids": sec_ids,
            "record_ids": rec_ids,
            "entity_id": eid_primary,
            "entity_ids": clean_eids,
            "paired_caption": caption,
            "priority": prio,
            "asset_role_override": role_override,
            "anchor_source": anchor_source,
        }


def _update_p1_chunk_facets(
    index_p1_path: Path,
    lconn: sqlite3.Connection,
    bound_rows: list[tuple[str, list[str], list[str], list[str]]],
) -> dict[str, int]:
    """将文本轨绑定的 asset_id 补充到 index_p1.db chunks.facets_json 的 lore.asset_id。"""
    if not index_p1_path.exists():
        return {"chunks_updated": 0}

    # record_id -> (section_id, unit_order)
    rec_coords: dict[str, tuple[str, int]] = {}
    for rid, sid, uord in lconn.execute(
        "SELECT record_id, section_id, unit_order FROM raw_units"
    ).fetchall():
        rec_coords[str(rid)] = (str(sid), int(uord))

    p1conn = sqlite3.connect(str(index_p1_path))
    try:
        p1conn.execute("PRAGMA journal_mode = WAL")
        chunks = p1conn.execute(
            "SELECT chunk_id, doc_id, section_id, chunk_order, "
            "start_unit_order, end_unit_order, facets_json FROM chunks"
        ).fetchall()

        chunks_by_sec: dict[str, list[tuple[str, int, int, int]]] = defaultdict(list)
        chunks_by_doc_first: dict[str, str] = {}
        facets_by_cid: dict[str, dict[str, Any]] = {}

        for cid, did, sid, c_ord, s_uord, e_uord, f_raw in chunks:
            cid_s, did_s, sid_s = str(cid), str(did), str(sid)
            chunks_by_sec[sid_s].append((cid_s, int(c_ord), int(s_uord), int(e_uord)))
            if int(c_ord) == 1 and did_s not in chunks_by_doc_first:
                chunks_by_doc_first[did_s] = cid_s
            try:
                fobj = json.loads(str(f_raw or "{}"))
                if not isinstance(fobj, dict):
                    fobj = {}
            except json.JSONDecodeError:
                fobj = {}
            facets_by_cid[cid_s] = fobj

        for sid_s in chunks_by_sec:
            chunks_by_sec[sid_s].sort(key=lambda x: x[1])

        chunk_assets: dict[str, list[str]] = defaultdict(list)
        for aid, doc_ids, sec_ids, rec_ids in bound_rows:
            matched_cids: list[str] = []
            for rid in rec_ids:
                coord = rec_coords.get(rid)
                if not coord:
                    continue
                sid_s, uord = coord
                for cid_s, _cord, su, eu in chunks_by_sec.get(sid_s, []):
                    if su <= uord <= eu:
                        matched_cids.append(cid_s)
            if not matched_cids and sec_ids:
                for sid_s in sec_ids:
                    sec_list = chunks_by_sec.get(sid_s)
                    if sec_list:
                        matched_cids.append(sec_list[0][0])
            if not matched_cids and doc_ids:
                for did_s in doc_ids:
                    cid0 = chunks_by_doc_first.get(did_s)
                    if cid0:
                        matched_cids.append(cid0)
            for cid_s in matched_cids:
                if aid not in chunk_assets[cid_s]:
                    chunk_assets[cid_s].append(aid)

        updates: list[tuple[str, str]] = []
        for cid_s, aids in chunk_assets.items():
            fobj = facets_by_cid[cid_s]
            changed = False
            if not fobj.get("lore.asset_id"):
                fobj["lore.asset_id"] = aids[0]
                changed = True
            existing_list = list(fobj.get("lore.asset_ids") or [])
            if not existing_list and fobj.get("lore.asset_id"):
                existing_list = [str(fobj["lore.asset_id"])]
            merged = list(dict.fromkeys([*existing_list, *aids]))
            if len(merged) > 1 and merged != existing_list:
                fobj["lore.asset_ids"] = merged
                changed = True
            if changed:
                updates.append((json.dumps(fobj, ensure_ascii=False), cid_s))

        if updates:
            p1conn.executemany("UPDATE chunks SET facets_json = ? WHERE chunk_id = ?", updates)
            p1conn.commit()
        p1conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        return {"chunks_updated": len(updates)}
    finally:
        p1conn.close()


def _refresh_cartridge_manifest(
    cartridge_dir: Path,
    *,
    media_manifest_path: Path,
    total_elmo_assets: int,
) -> dict[str, Any]:
    """保留核心卡带 manifest.json 既有字段，刷新数据库校验和与媒体清单指纹。"""
    mf_path = cartridge_dir / "manifest.json"
    if mf_path.exists():
        mf = json.loads(mf_path.read_text(encoding="utf-8"))
    else:
        mf = {
            "schema_version": "2.0",
            "tag_registry_version": "2.0",
            "space_id": cartridge_dir.name,
        }

    files_meta: dict[str, Any] = dict(mf.get("files") or {})
    for rel in ("ledger.db", "index_p1.db", "media_manifest.json"):
        p = cartridge_dir / rel
        if p.exists():
            files_meta[rel] = {"bytes": p.stat().st_size, "sha256": sha256_file(p)}

    mf.setdefault("min_engine_version", "0.1.0")
    mf.setdefault("ledger_db", "ledger.db")
    mf.setdefault("index_p1_db", "index_p1.db")
    mf.setdefault("hash_contract_version", "h2")
    media_dir = cartridge_dir / "media"
    media_bytes = (
        sum(p.stat().st_size for p in media_dir.rglob("*") if p.is_file())
        if media_dir.is_dir()
        else 0
    )
    total_bytes = sum(p.stat().st_size for p in cartridge_dir.rglob("*") if p.is_file())
    mf["media_bytes"] = media_bytes
    mf["core_bytes"] = max(0, total_bytes - media_bytes)
    mf["files"] = files_meta
    mf["media_manifest"] = media_manifest_path.name
    mf["media_manifest_sha256"] = sha256_file(media_manifest_path)
    mf["elmo_media_count"] = total_elmo_assets
    mf["media_pack_optional"] = True
    mf_path.write_text(json.dumps(mf, ensure_ascii=False, indent=2), encoding="utf-8")
    return mf


def _cg_family_keys(work: str, source_archive: str) -> tuple[str | None, str | None]:
    """抽取 CG 系列精确键（cg_NN_word）与单义编号键（cg_NN），用于同编号家族继承。"""
    stem = Path(source_archive).stem
    cleaned = re.sub(r"-hd-[0-9a-f]+$", "", stem, flags=re.IGNORECASE)
    norm_s = re.sub(r"[^a-z0-9]+", "_", cleaned.lower()).strip("_")
    series_key: str | None = None
    num_key: str | None = None
    m_ser = re.match(r"^(cg_\d+_[a-z]+)", norm_s)
    if m_ser:
        series_key = f"{work}:{m_ser.group(1)}"
    m_num = re.match(r"^(cg_\d+)(?:_|$)", norm_s)
    if m_num:
        num_key = f"{work}:{m_num.group(1)}"
    m_batch = re.match(r"^(202\d{3}_[a-z]+)", norm_s)
    if m_batch and not series_key:
        series_key = f"{work}:{m_batch.group(1)}"
    return series_key, num_key


def ingest_elmo_media(
    *,
    elmo_root: Path,
    cartridge_dir: Path,
    update_p1_facets: bool = True,
    copy_files: bool = True,
    manual_anchors_path: Path | None = None,
    index_p1_path: Path | None = None,
    space_id: str | None = None,
) -> dict[str, Any]:
    """将审签名单图片无损落盘到 media/ 并幂等写入 ledger.db、media_manifest.json 与 P1 facets。"""
    elmo_root = elmo_root.resolve()
    cartridge_dir = cartridge_dir.resolve()
    ledger_path = cartridge_dir / "ledger.db"
    eff_index_p1 = resolve_space_index_p1_path(cartridge_dir, index_p1_path)
    if not ledger_path.exists():
        raise FileNotFoundError(f"目标卡带账本不存在: {ledger_path}")

    items, filter_stats = collect_approved_elmo_media(elmo_root)

    lconn = sqlite3.connect(str(ledger_path))
    try:
        lconn.execute("PRAGMA journal_mode = WAL")
        migrated = ensure_media_schema(lconn)
        resolver = _DeterministicAnchorResolver(
            elmo_root,
            lconn,
            manual_anchors_path=manual_anchors_path,
        )

        copied_files = 0
        skipped_existing_files = 0
        manifest_assets: list[dict[str, Any]] = []
        media_db_rows: list[tuple[Any, ...]] = []
        entity_link_rows: list[tuple[str, str, str, int, str, str]] = []
        bound_for_p1: list[tuple[str, list[str], list[str], list[str]]] = []

        track_stats = {
            "text_doc_bound": 0,
            "text_section_bound": 0,
            "text_unit_bound": 0,
            "entity_bound": 0,
            "family_inherited_count": 0,
            "by_role_total": defaultdict(int),
            "by_role_doc_bound": defaultdict(int),
            "by_role_entity_bound": defaultdict(int),
        }
        seen_blobs: dict[str, int] = {}

        # Pass 1：解析全部条目并收集 CG 系列家族（img/bg、img/g2cg、img/g1cg）文档锚点
        resolved_records: list[
            tuple[ApprovedMediaItem, str, str, str, int, int, int, dict[str, Any]]
        ] = []
        series_doc_sets: dict[str, set[tuple[str, ...]]] = defaultdict(set)
        num_doc_sets: dict[str, set[tuple[str, ...]]] = defaultdict(set)

        for item in items:
            sha = sha256_file(item.source_path)
            ext = item.source_path.suffix.lstrip(".").lower() or "webp"
            rel_path = f"media/{item.work}/{sha[:2]}/{sha}.{ext}"
            dst_path = cartridge_dir / rel_path
            size_bytes = item.source_path.stat().st_size

            with Image.open(item.source_path) as im:
                width, height = im.size

            if copy_files:
                dst_path.parent.mkdir(parents=True, exist_ok=True)
                if (
                    dst_path.exists()
                    and dst_path.stat().st_size == size_bytes
                    and sha256_file(dst_path) == sha
                ):
                    skipped_existing_files += 1
                else:
                    shutil.copy2(item.source_path, dst_path)
                    copied_files += 1

            seen_blobs[rel_path] = size_bytes
            binding = resolver.resolve_item(item)
            resolved_records.append(
                (item, sha, ext, rel_path, size_bytes, width, height, binding)
            )
            if binding["doc_ids"] and item.site_rel.startswith(
                ("img/bg/", "img/g2cg/", "img/g1cg/")
            ):
                s_key, n_key = _cg_family_keys(item.work, item.source_archive)
                d_tup = tuple(sorted(set(binding["doc_ids"])))
                if s_key:
                    series_doc_sets[s_key].add(d_tup)
                if n_key:
                    num_doc_sets[n_key].add(d_tup)

        # 仅保留无歧义的家族映射（同一个 CG 系列/编号指向唯一一致 doc_ids）
        unambiguous_series: dict[str, list[str]] = {
            k: list(next(iter(v))) for k, v in series_doc_sets.items() if len(v) == 1
        }
        unambiguous_num: dict[str, list[str]] = {
            k: list(next(iter(v))) for k, v in num_doc_sets.items() if len(v) == 1
        }

        # Pass 2：对无 doc_ids 的 g2cg/g1cg 孤儿执行同编号 CG 家族继承并组装落库记录
        for item, sha, ext, rel_path, size_bytes, width, height, binding in resolved_records:
            doc_ids: list[str] = list(binding["doc_ids"])
            sec_ids: list[str] = list(binding["section_ids"])
            rec_ids: list[str] = list(binding["record_ids"])
            eid: str | None = binding["entity_id"]
            all_eids: list[str] = list(binding["entity_ids"])
            caption: str = binding["paired_caption"]
            prio: int = int(binding["priority"])
            effective_role: str = str(binding.get("asset_role_override") or item.asset_role)
            anchor_source: str | None = binding.get("anchor_source")

            if not doc_ids and item.site_rel.startswith(("img/g2cg/", "img/g1cg/")):
                s_key, n_key = _cg_family_keys(item.work, item.source_archive)
                inherited = (
                    unambiguous_series.get(s_key or "")
                    or unambiguous_num.get(n_key or "")
                    or []
                )
                if inherited:
                    doc_ids.extend(inherited)
                    anchor_source = anchor_source or "cg_series_family"
                    track_stats["family_inherited_count"] += 1

            track_stats["by_role_total"][effective_role] += 1
            if doc_ids:
                track_stats["text_doc_bound"] += 1
                track_stats["by_role_doc_bound"][effective_role] += 1
            if sec_ids:
                track_stats["text_section_bound"] += 1
            if rec_ids:
                track_stats["text_unit_bound"] += 1
            if eid:
                track_stats["entity_bound"] += 1
                track_stats["by_role_entity_bound"][effective_role] += 1

            mime = mimetypes.guess_type(item.source_path.name)[0] or f"image/{ext}"
            meta_obj: dict[str, Any] = {
                "asset_role": effective_role,
                "width": width,
                "height": height,
                "mime_type": mime,
                "source_rel_site": item.site_rel,
            }
            if anchor_source:
                meta_obj["anchor_source"] = anchor_source
            if doc_ids:
                meta_obj["doc_ids"] = doc_ids
            if sec_ids:
                meta_obj["section_ids"] = sec_ids
            if rec_ids:
                meta_obj["record_ids"] = rec_ids
            if eid:
                meta_obj["entity_id"] = eid
            if all_eids:
                meta_obj["entity_ids"] = all_eids

            media_db_rows.append(
                (
                    item.asset_id,
                    item.work,
                    item.source_archive,
                    rel_path,
                    ext,
                    size_bytes,
                    sha,
                    10,
                    caption,
                    None,
                    None,
                    json.dumps(meta_obj, ensure_ascii=False),
                )
            )
            for ceid in all_eids:
                entity_link_rows.append(
                    (
                        ceid,
                        item.asset_id,
                        effective_role,
                        prio,
                        item.work,
                        "elmo_deterministic",
                    )
                )
            if doc_ids or sec_ids or rec_ids:
                bound_for_p1.append((item.asset_id, doc_ids, sec_ids, rec_ids))

            manifest_assets.append(
                {
                    "asset_id": item.asset_id,
                    "work": item.work,
                    "asset_role": effective_role,
                    "relative_path": rel_path,
                    "source_archive": item.source_archive,
                    "sha256": sha,
                    "size_bytes": size_bytes,
                    "width": width,
                    "height": height,
                    "entity_id": eid,
                }
            )

        # 幂等写入 media_assets（绝不触碰 leak:media:*）
        lconn.executemany(
            """
            INSERT OR REPLACE INTO media_assets (
                asset_id, work, source_archive, relative_path, file_ext,
                size_bytes, sha256, canon_tier, paired_caption,
                vlm_caption_json, vlm_summary_cn, meta_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            media_db_rows,
        )
        lconn.execute("DELETE FROM entity_media_links WHERE source = 'elmo_deterministic'")
        lconn.executemany(
            """
            INSERT OR REPLACE INTO entity_media_links (
                entity_id, asset_id, asset_role, priority, work, source
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            entity_link_rows,
        )
        append_changelog(lconn, "media_assets", "elmo:media:batch", "upsert")
        lconn.commit()

        p1_res = {"chunks_updated": 0}
        if update_p1_facets:
            p1_res = _update_p1_chunk_facets(eff_index_p1, lconn, bound_for_p1)

        total_media_rows = int(lconn.execute("SELECT COUNT(*) FROM media_assets").fetchone()[0])
        leak_media_rows = int(
            lconn.execute("SELECT COUNT(*) FROM media_assets WHERE work = 'leak'").fetchone()[0]
        )
        elmo_media_rows = int(
            lconn.execute(
                "SELECT COUNT(*) FROM media_assets WHERE asset_id LIKE 'elmo:media:%'"
            ).fetchone()[0]
        )
        lconn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        lconn.close()

    eff_space_id = space_id or (
        "official_canon" if cartridge_dir.name == "data" else cartridge_dir.name
    )
    media_manifest = {
        "schema_version": "2.0",
        "space_id": eff_space_id,
        "built_at": _utc_now_iso(),
        "total_assets": len(manifest_assets),
        "unique_blobs": len(seen_blobs),
        "total_blob_bytes": sum(seen_blobs.values()),
        "total_logical_bytes": sum(a["size_bytes"] for a in manifest_assets),
        "assets": manifest_assets,
    }
    media_manifest_path = cartridge_dir / "media_manifest.json"
    media_manifest_path.write_text(
        json.dumps(media_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    if (cartridge_dir / "manifest.json").exists() or cartridge_dir.name != "data":
        _refresh_cartridge_manifest(
            cartridge_dir,
            media_manifest_path=media_manifest_path,
            total_elmo_assets=elmo_media_rows,
        )

    return {
        "schema_migrated": migrated,
        "selected_count": len(items),
        "copied_files": copied_files,
        "skipped_existing_files": skipped_existing_files,
        "unique_blobs": len(seen_blobs),
        "total_media_assets_in_db": total_media_rows,
        "leak_media_preserved": leak_media_rows,
        "elmo_media_in_db": elmo_media_rows,
        "entity_media_links": len(entity_link_rows),
        "p1_chunks_updated": p1_res["chunks_updated"],
        "filter_stats": filter_stats,
        "track_stats": {
            "text_doc_bound": track_stats["text_doc_bound"],
            "text_section_bound": track_stats["text_section_bound"],
            "text_unit_bound": track_stats["text_unit_bound"],
            "entity_bound": track_stats["entity_bound"],
            "by_role_total": dict(track_stats["by_role_total"]),
            "by_role_doc_bound": dict(track_stats["by_role_doc_bound"]),
            "by_role_entity_bound": dict(track_stats["by_role_entity_bound"]),
        },
        "media_manifest_path": str(media_manifest_path),
    }


def verify_media_pack(cartridge_dir: Path, *, check_hash: bool = True) -> dict[str, Any]:
    """校验可选媒体包的文件存在性、大小与 SHA-256 完整性。"""
    cartridge_dir = cartridge_dir.resolve()
    mf_path = cartridge_dir / "media_manifest.json"
    if not mf_path.exists():
        raise FileNotFoundError(f"未找到媒体清单: {mf_path}")
    mf = json.loads(mf_path.read_text(encoding="utf-8"))
    assets = mf.get("assets") or []

    present = 0
    missing: list[str] = []
    corrupted: list[dict[str, str]] = []
    checked_blobs: dict[str, str] = {}

    for item in assets:
        rel = str(item.get("relative_path") or "")
        expected_sha = str(item.get("sha256") or "")
        expected_size = int(item.get("size_bytes") or 0)
        fpath = cartridge_dir / rel
        if not fpath.is_file():
            missing.append(rel)
            continue
        if fpath.stat().st_size != expected_size:
            corrupted.append({"relative_path": rel, "reason": "size_mismatch"})
            continue
        if check_hash:
            actual_sha = checked_blobs.get(rel)
            if actual_sha is None:
                actual_sha = sha256_file(fpath)
                checked_blobs[rel] = actual_sha
            if actual_sha != expected_sha:
                corrupted.append({"relative_path": rel, "reason": "sha256_mismatch"})
                continue
        present += 1

    return {
        "cartridge_dir": str(cartridge_dir),
        "total_assets": len(assets),
        "unique_blobs": int(mf.get("unique_blobs") or len(checked_blobs)),
        "present_assets": present,
        "missing_assets": len(missing),
        "corrupted_assets": len(corrupted),
        "pack_complete": len(missing) == 0 and len(corrupted) == 0,
        "missing_sample": missing[:10],
        "corrupted_sample": corrupted[:10],
    }


def export_media_pack(
    cartridge_dir: Path,
    output_path: Path,
    *,
    fmt: Literal["tar.zst", "zip"] = "tar.zst",
    archive_prefix: str = "official_canon",
    zstd_level: int = 3,
) -> dict[str, Any]:
    """将 media_manifest.json 与 media/ 打包为独立媒体压缩包（默认带 official_canon/ 前缀）。"""
    cartridge_dir = cartridge_dir.resolve()
    output_path = output_path.resolve()
    output_path.parent.mkdir(parents=True, exist_ok=True)
    mf_path = cartridge_dir / "media_manifest.json"
    media_dir = cartridge_dir / "media"
    if not mf_path.exists():
        raise FileNotFoundError(f"未找到媒体清单: {mf_path}")

    prefix = archive_prefix.strip("/")
    arc_prefix = f"{prefix}/" if prefix else ""

    media_files = (
        sorted(p for p in media_dir.rglob("*") if p.is_file()) if media_dir.is_dir() else []
    )
    file_entries: list[tuple[Path, str]] = [(mf_path, f"{arc_prefix}media_manifest.json")] + [
        (p, f"{arc_prefix}{p.relative_to(cartridge_dir).as_posix()}") for p in media_files
    ]

    if fmt == "zip":
        with zipfile.ZipFile(output_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for src, arcname in file_entries:
                zf.write(src, arcname=arcname)
    else:
        try:
            import zstandard as zstd
        except ImportError as exc:
            raise RuntimeError("打包 .tar.zst 需要 zstandard 依赖，或改用 --format zip") from exc
        cctx = zstd.ZstdCompressor(level=zstd_level)
        with (
            output_path.open("wb") as raw_out,
            cctx.stream_writer(raw_out) as zstream,
            tarfile.open(fileobj=zstream, mode="w|") as tf,
        ):
            for src, arcname in file_entries:
                tf.add(src, arcname=arcname)

    return {
        "output_path": str(output_path),
        "format": fmt,
        "archive_prefix": prefix,
        "packed_files": len(file_entries),
        "archive_bytes": output_path.stat().st_size,
        "sha256": sha256_file(output_path),
    }
