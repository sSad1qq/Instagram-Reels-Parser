-- Необязательные признаки для сравнения сюжетов. Обычные кадры и
-- подписи нужны и дальше, в том числе для поиска повторных публикаций.
CREATE TABLE scene_features (
    capture_id TEXT PRIMARY KEY NOT NULL REFERENCES media_features(capture_id),
    version TEXT NOT NULL,
    vector BLOB NOT NULL
);

-- Исключение действует и после появления записи или изменения заметки.
-- Все оценки и исходный текст остаются в истории.
CREATE TABLE preference_exclusions (
    item_id INTEGER PRIMARY KEY REFERENCES feedback_items(id)
);

ALTER TABLE preference_versions ADD COLUMN focus TEXT NOT NULL DEFAULT 'examples'
    CHECK (focus IN ('examples', 'interaction'));
ALTER TABLE preference_decisions ADD COLUMN scene_positive REAL
    CHECK (scene_positive BETWEEN -1 AND 1);
ALTER TABLE preference_decisions ADD COLUMN scene_negative REAL
    CHECK (scene_negative BETWEEN -1 AND 1);
ALTER TABLE judgments ADD COLUMN interaction TEXT
    CHECK (interaction IN ('dialogue', 'exchange', 'absent', 'unclear'));
ALTER TABLE judgments ADD COLUMN adult_flirt INTEGER
    CHECK (adult_flirt IN (0, 1));
