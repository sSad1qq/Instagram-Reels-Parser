-- Обычная база не содержит строк. В архиве и до сверки восстановленной
-- базы запрет записи путешествует вместе с SQLite, даже без файлов настроек.
CREATE TABLE recovery_hold (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    created_at TEXT NOT NULL,
    source_schema INTEGER NOT NULL CHECK (source_schema BETWEEN 1 AND 12),
    trial TEXT,
    restore_id TEXT CHECK (restore_id IS NULL OR length(restore_id) = 32)
);
