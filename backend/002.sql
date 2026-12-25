BEGIN IMMEDIATE;
ALTER TABLE item ADD COLUMN archived_at TEXT;
CREATE TABLE sync_file_new (
    item_id TEXT PRIMARY KEY REFERENCES item,
    folder_id TEXT NOT NULL REFERENCES folder,
    relative_path TEXT NOT NULL,
    path_key TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1 CHECK(active IN (0,1)),
    last_sync TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
) STRICT;
INSERT INTO sync_file_new(item_id, folder_id, relative_path, path_key, active, last_sync)
    SELECT item_id, folder_id, relative_path, path_key, 1, last_sync FROM sync_file;
DROP TABLE sync_file;
ALTER TABLE sync_file_new RENAME TO sync_file;
CREATE UNIQUE INDEX sync_file_active_path ON sync_file(folder_id, path_key) WHERE active=1;
CREATE INDEX sync_file_folder_path ON sync_file(folder_id, path_key);
CREATE TRIGGER item_archive_sync AFTER UPDATE OF archived_at ON item BEGIN
    UPDATE sync_file SET active = CASE WHEN new.archived_at IS NULL THEN 1 ELSE 0 END
    WHERE item_id = new.id;
END;
PRAGMA user_version=2;
COMMIT;
