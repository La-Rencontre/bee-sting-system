-- 独立不可变原始底账数据库 Schema（SQLite WAL 模式）
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS documents (
    doc_id TEXT PRIMARY KEY,
    work TEXT NOT NULL,
    doc_type TEXT NOT NULL,
    title_cn TEXT NOT NULL,
    title_json TEXT NOT NULL DEFAULT '{}',
    canon_tier INTEGER NOT NULL,
    lang_primary TEXT NOT NULL,
    draft_family TEXT,
    is_primary_in_family INTEGER NOT NULL DEFAULT 1,
    release_ver TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT,
    canonical_cluster_id TEXT,
    source_path TEXT NOT NULL,
    source_sha256 TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS sections (
    section_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    parent_section_id TEXT,
    section_order INTEGER NOT NULL,
    title_cn TEXT NOT NULL,
    title_json TEXT NOT NULL DEFAULT '{}',
    source_ref TEXT,
    meta_json TEXT NOT NULL DEFAULT '{}',
    FOREIGN KEY (doc_id) REFERENCES documents (doc_id) ON DELETE CASCADE,
    FOREIGN KEY (parent_section_id) REFERENCES sections (section_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS db_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS entities (
    entity_id TEXT PRIMARY KEY,
    category TEXT NOT NULL,
    canonical_name_cn TEXT NOT NULL,
    names_json TEXT NOT NULL DEFAULT '{}',
    attributes_json TEXT NOT NULL DEFAULT '{}',
    merged_into_entity_id TEXT REFERENCES entities (entity_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS external_id_map (
    external_source TEXT NOT NULL,
    external_id TEXT NOT NULL,
    internal_table TEXT NOT NULL,
    internal_id TEXT NOT NULL,
    meta_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    PRIMARY KEY (external_source, external_id, internal_table)
);

CREATE TABLE IF NOT EXISTS tag_assertions (
    assertion_id TEXT PRIMARY KEY,
    target_table TEXT NOT NULL,
    target_id TEXT NOT NULL,
    tag_name TEXT NOT NULL,
    tag_value_json TEXT NOT NULL,
    source TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    active INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tag_registry (
    tag_name TEXT PRIMARY KEY,
    namespace TEXT NOT NULL,
    display_name_cn TEXT NOT NULL,
    description_cn TEXT NOT NULL DEFAULT '',
    value_type TEXT NOT NULL DEFAULT 'string',
    ui_priority INTEGER NOT NULL DEFAULT 50,
    default_value_json TEXT NOT NULL DEFAULT 'null',
    searchable INTEGER NOT NULL DEFAULT 1,
    display_mode TEXT NOT NULL DEFAULT 'inline_badge',
    deprecated_alias TEXT,
    status TEXT NOT NULL DEFAULT 'active',
    llm_handling_rule TEXT NOT NULL DEFAULT '',
    disclosure_required INTEGER NOT NULL DEFAULT 0,
    allowed_values_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS entity_aliases (
    alias_id INTEGER PRIMARY KEY AUTOINCREMENT,
    alias_text TEXT NOT NULL,
    lang TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    source TEXT NOT NULL,
    attested_count INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (entity_id) REFERENCES entities (entity_id) ON DELETE CASCADE,
    UNIQUE (alias_text, lang, entity_id, source)
);

CREATE TABLE IF NOT EXISTS raw_units (
    record_id TEXT PRIMARY KEY,
    doc_id TEXT NOT NULL,
    section_id TEXT NOT NULL,
    unit_order INTEGER NOT NULL,
    unit_type TEXT NOT NULL,
    speaker_raw TEXT,
    entity_id TEXT,
    choice_target_order INTEGER,
    lang_primary TEXT NOT NULL,
    text_primary TEXT NOT NULL,
    translations_json TEXT NOT NULL DEFAULT '{}',
    story_year_hint INTEGER,
    canon_tier INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    superseded_by TEXT,
    index_in_rag INTEGER NOT NULL DEFAULT 1,
    FOREIGN KEY (doc_id) REFERENCES documents (doc_id) ON DELETE CASCADE,
    FOREIGN KEY (section_id) REFERENCES sections (section_id) ON DELETE CASCADE,
    FOREIGN KEY (entity_id) REFERENCES entities (entity_id) ON DELETE SET NULL
);

CREATE TABLE IF NOT EXISTS timeline_refs (
    ref_id TEXT PRIMARY KEY,
    ref_source TEXT NOT NULL,
    event_type TEXT NOT NULL,
    title TEXT NOT NULL,
    start_time TEXT,
    end_time TEXT,
    start_year INTEGER,
    end_year INTEGER,
    time_precision TEXT,
    precision_status TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    linked_doc_ids_json TEXT NOT NULL DEFAULT '[]',
    index_in_rag INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS retcon_links (
    retcon_id TEXT PRIMARY KEY,
    topic TEXT NOT NULL,
    old_record_id TEXT NOT NULL,
    new_record_id TEXT NOT NULL,
    old_canon_tier INTEGER NOT NULL,
    new_canon_tier INTEGER NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'confirmed',
    meta_json TEXT NOT NULL DEFAULT '{}'
);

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
);

CREATE INDEX IF NOT EXISTS idx_media_assets_sha256
    ON media_assets (sha256);

CREATE TABLE IF NOT EXISTS entity_media_links (
    entity_id TEXT NOT NULL,
    asset_id TEXT NOT NULL,
    asset_role TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 50,
    work TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'elmo_deterministic',
    PRIMARY KEY (entity_id, asset_id)
);

CREATE INDEX IF NOT EXISTS idx_entity_media_links_entity
    ON entity_media_links (entity_id, priority DESC);

CREATE TABLE IF NOT EXISTS open_cases (
    case_id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    summary_cn TEXT NOT NULL,
    involved_entity_ids_json TEXT NOT NULL DEFAULT '[]',
    anchor_refs_json TEXT NOT NULL DEFAULT '[]',
    hypotheses_json TEXT NOT NULL DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'open',
    priority INTEGER NOT NULL DEFAULT 50,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_open_cases_status
    ON open_cases (status, priority DESC, updated_at DESC);

CREATE TABLE IF NOT EXISTS changelog (
    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
    table_name TEXT NOT NULL,
    record_id TEXT NOT NULL,
    op TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_documents_work_type_tier
    ON documents (work, doc_type, canon_tier);
CREATE INDEX IF NOT EXISTS idx_documents_draft_family
    ON documents (draft_family, is_primary_in_family);
CREATE INDEX IF NOT EXISTS idx_sections_doc_order
    ON sections (doc_id, section_order);
CREATE INDEX IF NOT EXISTS idx_raw_units_doc_sec_order
    ON raw_units (doc_id, section_id, unit_order);
CREATE INDEX IF NOT EXISTS idx_raw_units_tier_status_rag
    ON raw_units (canon_tier, status, index_in_rag);
CREATE INDEX IF NOT EXISTS idx_raw_units_entity
    ON raw_units (entity_id);
CREATE INDEX IF NOT EXISTS idx_entity_aliases_lookup
    ON entity_aliases (alias_text, lang);
CREATE INDEX IF NOT EXISTS idx_timeline_refs_source_year
    ON timeline_refs (ref_source, start_year, precision_status);
CREATE INDEX IF NOT EXISTS idx_entities_merged
    ON entities (merged_into_entity_id);
CREATE INDEX IF NOT EXISTS idx_external_id_map_internal
    ON external_id_map (internal_table, internal_id);
CREATE INDEX IF NOT EXISTS idx_tag_assertions_target
    ON tag_assertions (target_table, target_id, active, priority);
CREATE INDEX IF NOT EXISTS idx_tag_assertions_tag
    ON tag_assertions (tag_name, active);
