-- 内容寻址衍生增强附属库 Schema（按 raw_hash 隔离存储，可安全跨重建复用）
PRAGMA journal_mode = WAL;
PRAGMA synchronous = NORMAL;

CREATE TABLE IF NOT EXISTS db_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chunk_enrichments (
    raw_hash TEXT PRIMARY KEY,
    entity_ids_json TEXT NOT NULL DEFAULT '[]',
    jieba_tokens TEXT NOT NULL DEFAULT '',
    chunk_summary TEXT NOT NULL DEFAULT '',
    chunk_keywords_json TEXT NOT NULL DEFAULT '[]',
    model_tag TEXT NOT NULL DEFAULT '',
    enrich_version TEXT NOT NULL DEFAULT '1',
    embed_hash TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_enrichments (
    image_sha256 TEXT PRIMARY KEY,
    model_tag TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    vlm_caption_json TEXT NOT NULL,
    vlm_summary_cn TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_enrichments (
    raw_hash TEXT NOT NULL,
    task_type TEXT NOT NULL,
    prompt_ver TEXT NOT NULL,
    model_id TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    embed_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (raw_hash, task_type, prompt_ver, model_id)
);

CREATE TABLE IF NOT EXISTS section_doc_summaries (
    target_level TEXT NOT NULL,
    target_id TEXT NOT NULL,
    prompt_ver TEXT NOT NULL,
    model_id TEXT NOT NULL,
    summary_cn TEXT NOT NULL,
    story_year_min INTEGER,
    story_year_max INTEGER,
    year_evidence TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (target_level, target_id, prompt_ver)
);

CREATE INDEX IF NOT EXISTS idx_chunk_enrichments_embed
    ON chunk_enrichments (embed_hash);
CREATE INDEX IF NOT EXISTS idx_media_enrichments_model
    ON media_enrichments (model_tag, prompt_version);
CREATE INDEX IF NOT EXISTS idx_llm_enrichments_task_hash
    ON llm_enrichments (task_type, raw_hash);
