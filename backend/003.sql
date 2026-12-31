BEGIN IMMEDIATE;
CREATE TABLE citation_occurrence (
    id TEXT PRIMARY KEY,
    doc_key TEXT NOT NULL,
    doc_path TEXT NOT NULL,
    citation_key TEXT NOT NULL,
    work_id TEXT REFERENCES work(id),
    source_item_id TEXT REFERENCES item(id),
    source_revision_id INTEGER REFERENCES revision(id),
    source_revision INTEGER CHECK(source_revision IS NULL OR source_revision > 0),
    source_kind TEXT NOT NULL DEFAULT 'document' CHECK(source_kind IN ('document','note')),
    source_title TEXT NOT NULL DEFAULT '',
    source_relative_path TEXT NOT NULL DEFAULT '',
    page INTEGER CHECK(page IS NULL OR page > 0),
    excerpt TEXT NOT NULL,
    context TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(context)),
    ocr INTEGER NOT NULL DEFAULT 0 CHECK(ocr IN (0,1)),
    extraction_mode TEXT NOT NULL DEFAULT 'texto',
    anchor_prefix TEXT NOT NULL DEFAULT '',
    anchor_suffix TEXT NOT NULL DEFAULT '',
    anchor_sentence TEXT NOT NULL DEFAULT '',
    anchor_offset INTEGER NOT NULL DEFAULT 0 CHECK(anchor_offset >= 0),
    anchor_occurrence INTEGER NOT NULL DEFAULT 0 CHECK(anchor_occurrence >= 0),
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE INDEX citation_occurrence_doc_idx ON citation_occurrence(doc_key, citation_key);
CREATE INDEX citation_occurrence_item_idx ON citation_occurrence(source_item_id);
PRAGMA user_version=3;
COMMIT;
