-- Для новой оценки нужны файлы. Для сверки уже полученной достаточно реестра.
-- Оба этапа применяют одни и те же ограничения на отбор, речь и получателя.
CREATE VIEW evaluation_inputs AS
    SELECT v.recipient_id, p.version_id, c.id AS capture_id, c.reel_code,
           c.show_id, t.job_id AS speech_job_id, t.version AS speech_version, f.files_state
    FROM preference_decisions p
    JOIN preference_versions v ON v.id = p.version_id
    JOIN captures c ON c.id = p.capture_id
    JOIN media_features f ON f.capture_id = c.id
    JOIN jobs j ON j.id = p.speech_job_id AND j.stage = 'speech'
        AND j.reel_code = c.reel_code AND j.state = 'done' AND j.result_id = CAST(j.id AS TEXT)
    JOIN transcripts t ON t.job_id = j.id AND t.capture_id = c.id
    WHERE p.action = 'select'
      AND v.id = (SELECT max(id) FROM preference_versions WHERE recipient_id = v.recipient_id)
      AND NOT EXISTS (SELECT 1 FROM feedback_items i
                      WHERE i.recipient_id = v.recipient_id AND i.reel_code = c.reel_code)
      AND NOT EXISTS (SELECT 1 FROM deliveries d
                      WHERE d.recipient_id = v.recipient_id AND d.reel_code = c.reel_code);

DROP VIEW judge_candidates;
CREATE VIEW judge_candidates AS
    SELECT recipient_id, version_id, capture_id, reel_code, show_id, speech_job_id, speech_version
    FROM evaluation_inputs WHERE files_state = 'ready';

-- Пустая подборка тоже занимает свой день. Версия и лимит не входят в ключ повтора.
CREATE TABLE digests (
    id INTEGER PRIMARY KEY,
    recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
    day TEXT NOT NULL CHECK (length(day) = 10 AND date(day) IS day),
    version_id INTEGER NOT NULL REFERENCES preference_versions(id),
    rules TEXT NOT NULL,
    analysis TEXT NOT NULL,
    model TEXT NOT NULL,
    size_limit INTEGER NOT NULL CHECK (size_limit > 0),
    eligible INTEGER NOT NULL CHECK (eligible >= 0),
    stale INTEGER NOT NULL CHECK (stale >= 0),
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (recipient_id, day)
);

-- Оставляем связь с конкретным решением и для перезаливов. Копии не получают карточку.
CREATE TABLE digest_items (
    digest_id INTEGER NOT NULL REFERENCES digests(id),
    job_id INTEGER NOT NULL REFERENCES judgments(job_id),
    position INTEGER CHECK (position > 0),
    delivery_id INTEGER UNIQUE REFERENCES deliveries(id),
    duplicate_of INTEGER REFERENCES shows(id),
    PRIMARY KEY (digest_id, job_id),
    UNIQUE (digest_id, position),
    CHECK ((position IS NOT NULL) = (delivery_id IS NOT NULL)),
    CHECK ((position IS NULL) = (duplicate_of IS NOT NULL))
);
CREATE INDEX digest_copies ON digest_items(job_id) WHERE duplicate_of IS NOT NULL;
