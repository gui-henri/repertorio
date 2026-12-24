BEGIN IMMEDIATE;
CREATE TABLE device (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, last_seen TEXT
) STRICT;
CREATE TABLE folder (
    id TEXT PRIMARY KEY, device_id TEXT NOT NULL REFERENCES device,
    label TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0,1)),
    UNIQUE(device_id,label)
) STRICT;

-- A identidade do item permanece igual quando o conteúdo muda.
CREATE TABLE item (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('note','document','bibliography')),
    title TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
CREATE TABLE sync_file (
    item_id TEXT PRIMARY KEY REFERENCES item,
    folder_id TEXT NOT NULL REFERENCES folder,
    relative_path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    last_sync TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(folder_id,path_key)
) STRICT;
CREATE TABLE object_store (
    digest TEXT PRIMARY KEY CHECK(length(digest)=64 AND digest NOT GLOB '*[^0-9a-f]*'),
    byte_count INTEGER NOT NULL CHECK(byte_count>0)
) STRICT;
CREATE TABLE revision (
    id INTEGER PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES item,
    number INTEGER NOT NULL CHECK(number>0),
    digest TEXT NOT NULL REFERENCES object_store,
    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE(item_id,number)
) STRICT;
CREATE TRIGGER revision_immutable BEFORE UPDATE ON revision BEGIN
    SELECT RAISE(ABORT,'immutable revision');
END;
CREATE TRIGGER revision_preserve BEFORE DELETE ON revision BEGIN
    SELECT RAISE(ABORT,'protected history');
END;
CREATE VIEW current_revision AS
    SELECT r.* FROM revision r WHERE number=(
        SELECT max(number) FROM revision WHERE item_id=r.item_id
    );

CREATE TABLE work (
    id TEXT PRIMARY KEY, citation_key TEXT NOT NULL UNIQUE,
    entry_type TEXT NOT NULL, title TEXT NOT NULL, year INTEGER,
    doi TEXT COLLATE NOCASE UNIQUE, bibtex TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(metadata)),
    source_revision INTEGER REFERENCES revision
) STRICT;
CREATE TABLE item_work (
    item_id TEXT NOT NULL REFERENCES item, work_id TEXT NOT NULL REFERENCES work,
    relation TEXT NOT NULL, locator TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(item_id,work_id,relation,locator)
) STRICT;
CREATE UNIQUE INDEX single_document_work ON item_work(item_id) WHERE relation='identifies';
CREATE TABLE item_link (
    origin TEXT NOT NULL REFERENCES item, target TEXT NOT NULL REFERENCES item,
    relation TEXT NOT NULL, CHECK(origin<>target), PRIMARY KEY(origin,target,relation)
) STRICT;
CREATE TABLE tag (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE) STRICT;
CREATE TABLE item_tag (
    item_id TEXT NOT NULL REFERENCES item, tag_id INTEGER NOT NULL REFERENCES tag,
    PRIMARY KEY(item_id,tag_id)
) STRICT;

-- O processamento é separado da revisão imutável.
CREATE TABLE extraction (
    revision_id INTEGER PRIMARY KEY REFERENCES revision,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','working','ready','error')),
    text_content TEXT, error TEXT
) STRICT;
CREATE TABLE chunk (
    id INTEGER PRIMARY KEY, revision_id INTEGER NOT NULL REFERENCES extraction ON DELETE CASCADE,
    position INTEGER NOT NULL CHECK(position>=0), content TEXT NOT NULL, section TEXT,
    page_start INTEGER, page_end INTEGER, start_offset INTEGER, end_offset INTEGER,
    CHECK((page_start IS NULL)=(page_end IS NULL) AND page_start>0 AND page_end>=page_start),
    CHECK((start_offset IS NULL)=(end_offset IS NULL) AND start_offset>=0 AND end_offset>start_offset),
    UNIQUE(revision_id,position)
) STRICT;
CREATE VIRTUAL TABLE search USING fts5(content,content='chunk',content_rowid='id');
CREATE TRIGGER chunk_add AFTER INSERT ON chunk BEGIN
    INSERT INTO search(rowid,content) VALUES(new.id,new.content);
END;
CREATE TRIGGER chunk_remove AFTER DELETE ON chunk BEGIN
    INSERT INTO search(search,rowid,content) VALUES('delete',old.id,old.content);
END;
CREATE TRIGGER chunk_replace BEFORE UPDATE ON chunk BEGIN
    SELECT RAISE(ABORT,'replace chunk instead');
END;
CREATE TABLE embedding_model (
    id TEXT PRIMARY KEY, name TEXT NOT NULL, version TEXT NOT NULL,
    dimensions INTEGER NOT NULL CHECK(dimensions>0),
    UNIQUE(name,version), UNIQUE(id,dimensions)
) STRICT;
CREATE TABLE embedding (
    chunk_id INTEGER NOT NULL REFERENCES chunk ON DELETE CASCADE,
    model_id TEXT NOT NULL, dimensions INTEGER NOT NULL,
    vector BLOB NOT NULL CHECK(length(vector)=4*dimensions),
    FOREIGN KEY(model_id,dimensions) REFERENCES embedding_model(id,dimensions),
    PRIMARY KEY(chunk_id,model_id)
) STRICT;
PRAGMA user_version=1;
COMMIT;
