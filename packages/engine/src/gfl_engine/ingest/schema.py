"""WO-13 统一增量入库契约与双档位 Pydantic v2 校验模型（零重依赖版）。"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

TAG_NAME_RE = re.compile(r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")
_MUTATION_KEYS = {"op", "doc_id"}

STRICT_DOC_TYPES: frozenset[str] = frozenset(
    {
        "script",
        "codex",
        "dossier",
        "confidential_file",
        "comic",
        "voice",
        "leak_draft",
        "media_caption",
    }
)
FLEXIBLE_DOC_TYPES: frozenset[str] = STRICT_DOC_TYPES | frozenset(
    {"research_note", "entity_profile", "theory"}
)


class MediaAttachment(BaseModel):
    """多模态附件描述（本地路径 + 可选图注/OCR 文本）。"""

    source_path: str
    caption_cn: str = ""
    ocr_text: str = ""
    mime_type: str = ""
    target_unit_order: int | None = None

    @field_validator("source_path", mode="before")
    @classmethod
    def _coerce_path(cls, value: Any) -> str:
        if isinstance(value, Path):
            return str(value)
        return str(value)


class IngestUnit(BaseModel):
    """章节内原子文本单元（对应 ledger.db.raw_units）。"""

    record_id: str | None = None
    unit_order: int | None = None
    unit_type: str = "narration"
    speaker_raw: str | None = None
    entity_id: str | None = None
    text_primary: str
    lang_primary: str = "zh"
    translations: dict[str, str] = Field(default_factory=dict)
    story_year_hint: int | None = None
    index_in_rag: int = 1


class IngestSection(BaseModel):
    """文档内章节结构（支持显式 units 或便捷纯文本段落展开）。"""

    section_id: str | None = None
    section_order: int = 1
    section_title_cn: str | None = None
    summary_cn: str = ""
    units: list[IngestUnit] = Field(default_factory=list)
    text: str | None = None

    @model_validator(mode="after")
    def _expand_text_if_no_units(self) -> IngestSection:
        if not self.units and self.text and self.text.strip():
            lines = [ln.strip() for ln in self.text.splitlines() if ln.strip()]
            self.units = [
                IngestUnit(unit_order=idx, text_primary=ln) for idx, ln in enumerate(lines, 1)
            ]
        return self


class IngestTagAssertion(BaseModel):
    """入库时附带的非破坏性语义标签断言。"""

    target_table: Literal["documents", "sections", "raw_units"] = "documents"
    target_id: str | None = None
    tag_name: str
    value: Any
    priority: int = 50
    reason: str = ""
    source: str = "ingest"

    @field_validator("tag_name")
    @classmethod
    def _validate_tag_name(cls, value: str) -> str:
        v = value.strip()
        if v.startswith("sys."):
            raise ValueError(f"严禁外部写入 sys.* 系统保留标签: {v}")
        if not TAG_NAME_RE.fullmatch(v):
            raise ValueError(
                f"tag_name 必须符合 '<namespace>.<key>' 规范（如 user.note_topic），收到: {value!r}"
            )
        return v


class IngestMutation(BaseModel):
    """统一增量变更原语（upsert_doc / patch_doc / delete_doc / restore_doc / attach_media）。"""

    op: Literal["upsert_doc", "patch_doc", "delete_doc", "restore_doc", "attach_media"]
    doc_id: str
    space_id: str = "private_notes"
    validation_mode: Literal["strict", "flexible"] | None = None
    work: str | None = None
    doc_type: str | None = None
    title_cn: str | None = None
    section_title_cn: str | None = None
    summary_cn: str = ""
    canon_tier: int | None = None
    lang_primary: str = "zh"
    story_year_min: int | None = None
    story_year_max: int | None = None
    related_entities: list[str] = Field(default_factory=list)
    text: str | None = None
    units: list[IngestUnit] = Field(default_factory=list)
    sections: list[IngestSection] = Field(default_factory=list)
    tag_assertions: list[IngestTagAssertion] = Field(default_factory=list)
    attachments: list[MediaAttachment] = Field(default_factory=list)
    delete_mode: Literal["soft", "hard"] = "soft"
    source_path: str = "ingest://manual"
    meta: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_by_mode(self) -> IngestMutation:
        self.doc_id = self.doc_id.strip()
        if not self.doc_id:
            raise ValueError("doc_id 不能为空")

        if self.validation_mode is None:
            self.validation_mode = "strict" if self.space_id == "official_canon" else "flexible"

        if not self.sections and (self.text or self.units):
            self.sections = [
                IngestSection(
                    section_order=1,
                    section_title_cn=self.section_title_cn,
                    summary_cn=self.summary_cn,
                    units=list(self.units),
                    text=self.text,
                )
            ]

        if self.op == "upsert_doc":
            if self.validation_mode == "strict":
                if not (self.work and self.work.strip()):
                    raise ValueError("strict 模式 upsert_doc 必须提供非空 work")
                if self.doc_type not in STRICT_DOC_TYPES:
                    allowed = sorted(STRICT_DOC_TYPES)
                    raise ValueError(
                        f"strict 模式不允许 doc_type={self.doc_type!r}，可选: {allowed}"
                    )
                if not (self.title_cn and self.title_cn.strip()):
                    raise ValueError("strict 模式 upsert_doc 必须提供非空 title_cn")
                if self.canon_tier is None or not (10 <= int(self.canon_tier) <= 30):
                    raise ValueError("strict 模式要求 canon_tier 在 [10, 30] 区间内")
                if not self.sections and not self.attachments:
                    raise ValueError("strict 模式 upsert_doc 必须提供 sections 或 attachments")
                for sec in self.sections:
                    if not (sec.section_title_cn and sec.section_title_cn.strip()):
                        raise ValueError("strict 模式要求每个章节提供非空 section_title_cn")
            else:
                if not (self.title_cn and self.title_cn.strip()):
                    raise ValueError("flexible 模式 upsert_doc 必须提供非空 title_cn")
                if not self.work or not self.work.strip():
                    self.work = "cross_work"
                if self.doc_type is None or not self.doc_type.strip():
                    self.doc_type = "research_note"
                elif self.doc_type not in FLEXIBLE_DOC_TYPES:
                    raise ValueError(
                        f"flexible 模式不支持 doc_type={self.doc_type!r}，"
                        f"可选: {sorted(FLEXIBLE_DOC_TYPES)}"
                    )
                if self.canon_tier is None:
                    self.canon_tier = 50
                if not self.sections and self.attachments:
                    self.sections = [
                        IngestSection(
                            section_order=1,
                            section_title_cn=self.section_title_cn or self.title_cn,
                            summary_cn=self.summary_cn,
                        )
                    ]
                for sec in self.sections:
                    if not (sec.section_title_cn and sec.section_title_cn.strip()):
                        sec.section_title_cn = self.section_title_cn or self.title_cn

        elif self.op == "patch_doc":
            allowed_types = (
                STRICT_DOC_TYPES if self.validation_mode == "strict" else FLEXIBLE_DOC_TYPES
            )
            if self.doc_type is not None and self.doc_type not in allowed_types:
                raise ValueError(f"{self.validation_mode} 模式不允许 doc_type={self.doc_type!r}")
            if (
                self.validation_mode == "strict"
                and self.canon_tier is not None
                and not (10 <= int(self.canon_tier) <= 30)
            ):
                raise ValueError("strict 模式 patch_doc 要求 canon_tier 在 [10, 30] 区间内")
            if self.validation_mode == "flexible":
                fallback_sec_title = self.section_title_cn or self.title_cn
                for sec in self.sections:
                    if (
                        not (sec.section_title_cn and sec.section_title_cn.strip())
                        and fallback_sec_title
                    ):
                        sec.section_title_cn = fallback_sec_title

        elif self.op == "attach_media" and not self.attachments:
            raise ValueError("attach_media 原语至少需要提供一个 MediaAttachment")

        has_text = any(u.text_primary.strip() for sec in self.sections for u in sec.units)
        warn_list = list(dict.fromkeys(self.warnings))
        for att in self.attachments:
            if (
                not att.caption_cn.strip()
                and not att.ocr_text.strip()
                and (self.op == "attach_media" or not has_text)
                and "searchable_text_missing" not in warn_list
            ):
                warn_list.append("searchable_text_missing")
        self.warnings = warn_list
        return self


class IngestBatch(BaseModel):
    """批量增量变更包（将顶层 space_id 与 validation_mode 透传给缺省子条目）。"""

    space_id: str = "private_notes"
    validation_mode: Literal["strict", "flexible"] | None = None
    mutations: list[IngestMutation] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _propagate_batch_defaults(cls, raw: Any) -> Any:
        if not isinstance(raw, dict):
            return raw
        data = dict(raw)
        b_space = data.get("space_id", "private_notes")
        b_mode = data.get("validation_mode")
        muts = data.get("mutations")
        if isinstance(muts, list):
            patched: list[Any] = []
            for item in muts:
                if isinstance(item, dict):
                    copy_item = dict(item)
                    copy_item.setdefault("space_id", b_space)
                    if b_mode is not None and "validation_mode" not in copy_item:
                        copy_item["validation_mode"] = b_mode
                    patched.append(copy_item)
                else:
                    patched.append(item)
            data["mutations"] = patched
        return data


class DeltaManifest(BaseModel):
    """增量投影产出清单：精准记录本次 P1 与媒体变更集合供 M3 差量同步。"""

    space_id: str
    affected_doc_ids: list[str] = Field(default_factory=list)
    skipped_unchanged_doc_ids: list[str] = Field(default_factory=list)
    deleted_doc_ids: list[str] = Field(default_factory=list)
    restored_doc_ids: list[str] = Field(default_factory=list)
    upserted_chunk_ids: list[str] = Field(default_factory=list)
    deleted_chunk_ids: list[str] = Field(default_factory=list)
    upserted_section_ids: list[str] = Field(default_factory=list)
    deleted_section_ids: list[str] = Field(default_factory=list)
    added_media_ids: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


IngestDelta = DeltaManifest

_VOLATILE_DOC_META_KEYS: frozenset[str] = frozenset(
    {
        "ingest_fingerprint",
        "story_year_min",
        "story_year_max",
        "related_entities",
        "summary_cn",
    }
)


def hash_canonical_document_payload(payload: dict[str, Any]) -> str:
    """对规范化文档载荷计算稳定 SHA-256 十六进制指纹。"""
    encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def compute_document_fingerprint(mut: IngestMutation) -> str:
    """计算 IngestMutation 的确定性规范内容指纹（元信息 + 有序单元 + 标签 + 附件）。"""
    work = mut.work or "cross_work"
    doc_type = mut.doc_type or "research_note"
    title_cn = mut.title_cn or mut.doc_id
    canon_tier = int(mut.canon_tier) if mut.canon_tier is not None else 50
    lang_primary = mut.lang_primary or "zh"
    clean_meta = {
        str(k): v for k, v in (mut.meta or {}).items() if k not in _VOLATILE_DOC_META_KEYS
    }

    sec_payloads: list[dict[str, Any]] = []
    if mut.sections:
        for s_idx, sec in enumerate(mut.sections, 1):
            sec_id = sec.section_id or f"{mut.doc_id}:s{sec.section_order or s_idx:03d}"
            sec_title = (sec.section_title_cn or sec_id).strip()
            sec_payloads.append(
                {
                    "section_title_cn": sec_title,
                    "summary_cn": (sec.summary_cn or "").strip(),
                    "units": [
                        {
                            "unit_type": u.unit_type,
                            "speaker_raw": u.speaker_raw,
                            "entity_id": u.entity_id,
                            "text_primary": u.text_primary,
                            "lang_primary": u.lang_primary or lang_primary,
                            "translations": dict(sorted((u.translations or {}).items())),
                            "story_year_hint": (
                                u.story_year_hint
                                if u.story_year_hint is not None
                                else mut.story_year_min
                            ),
                            "index_in_rag": int(u.index_in_rag),
                        }
                        for u in sec.units
                    ],
                }
            )
    elif mut.attachments:
        sec_payloads.append(
            {
                "section_title_cn": (mut.section_title_cn or title_cn).strip(),
                "summary_cn": "",
                "units": [],
            }
        )

    first_sec = (
        (mut.sections[0].section_id or f"{mut.doc_id}:s{mut.sections[0].section_order or 1:03d}")
        if mut.sections
        else f"{mut.doc_id}:s001"
    )
    tag_payloads = sorted(
        (
            a.target_table,
            a.target_id or (first_sec if a.target_table == "sections" else mut.doc_id),
            a.tag_name,
            json.dumps(a.value, ensure_ascii=False, sort_keys=True),
            int(a.priority),
            a.reason,
            a.source,
        )
        for a in mut.tag_assertions
    )

    att_payloads: list[tuple[str, str, str]] = []
    for att in mut.attachments:
        src = Path(att.source_path)
        if src.is_file():
            file_sha = hashlib.sha256(src.read_bytes()).hexdigest()
        else:
            file_sha = f"missing:{att.source_path}"
        att_payloads.append((file_sha, att.caption_cn.strip(), att.ocr_text.strip()))
    att_payloads.sort()

    canonical: dict[str, Any] = {
        "doc_id": mut.doc_id,
        "work": work,
        "doc_type": doc_type,
        "title_cn": title_cn,
        "canon_tier": canon_tier,
        "lang_primary": lang_primary,
        "story_year_min": mut.story_year_min,
        "story_year_max": mut.story_year_max,
        "related_entities": [str(e) for e in (mut.related_entities or [])],
        "summary_cn": (mut.summary_cn or "").strip(),
        "meta": clean_meta,
        "sections": sec_payloads,
        "tag_assertions": tag_payloads,
        "attachments": att_payloads,
    }
    if mut.op == "delete_doc":
        canonical["delete_mode"] = mut.delete_mode
    return hash_canonical_document_payload(canonical)


def mutation_from_proposal_payload(
    payload: str | dict[str, Any],
    *,
    default_space_id: str = "private_notes",
) -> IngestMutation:
    """把 staging.db `payload_json`（字符串或 dict）还原为 IngestMutation。"""
    data: Any = json.loads(payload) if isinstance(payload, str) else payload
    if not isinstance(data, dict):
        raise ValueError("提案负载必须是 JSON 对象")
    inner = data.get("mutation")
    if isinstance(inner, dict):
        data = inner
    data = dict(data)
    if not _MUTATION_KEYS.issubset(data):
        raise ValueError("提案负载缺少 op / doc_id，无法还原 IngestMutation")
    data.setdefault("space_id", default_space_id)
    return IngestMutation.model_validate(data)
