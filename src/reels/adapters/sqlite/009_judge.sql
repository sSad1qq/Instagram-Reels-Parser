-- Готовая расшифровка может существовать до отбора или появиться после него.
-- Сохраняем файлы между этими этапами и первым запуском judge, в том числе после обновления с 008.
CREATE VIEW judge_candidates AS
    SELECT v.recipient_id, p.version_id, c.id AS capture_id, c.reel_code,
           c.show_id, t.job_id AS speech_job_id, t.version AS speech_version
    FROM preference_decisions p
    JOIN preference_versions v ON v.id = p.version_id
    JOIN captures c ON c.id = p.capture_id
    JOIN media_features f ON f.capture_id = c.id
    JOIN jobs j ON j.id = p.speech_job_id AND j.stage = 'speech'
        AND j.reel_code = c.reel_code AND j.state = 'done' AND j.result_id = CAST(j.id AS TEXT)
    JOIN transcripts t ON t.job_id = j.id AND t.capture_id = c.id
    WHERE p.action = 'select' AND f.files_state = 'ready'
      AND v.id = (SELECT max(id) FROM preference_versions WHERE recipient_id = v.recipient_id)
      AND NOT EXISTS (SELECT 1 FROM feedback_items i
                      WHERE i.recipient_id = v.recipient_id AND i.reel_code = c.reel_code)
      AND NOT EXISTS (SELECT 1 FROM deliveries d
                      WHERE d.recipient_id = v.recipient_id AND d.reel_code = c.reel_code);

CREATE TABLE judgments (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
    version_id INTEGER NOT NULL,
    capture_id TEXT NOT NULL,
    decision TEXT NOT NULL CHECK (decision IN ('подходит', 'мимо', 'на проверку')),
    reason TEXT NOT NULL CHECK (length(trim(reason)) BETWEEN 1 AND 400),
    frames TEXT NOT NULL,
    quotes TEXT NOT NULL,
    missing TEXT NOT NULL,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    FOREIGN KEY (version_id, capture_id) REFERENCES preference_decisions(version_id, capture_id),
    CHECK (CASE WHEN decision = 'на проверку' THEN missing != '[]'
                ELSE frames != '[]' OR quotes != '[]' END)
);
CREATE INDEX judgments_by_selection ON judgments(version_id, capture_id);

-- Номер выдачи различает запросы до и после паузы даже при одном номере попытки.
CREATE TABLE judge_calls (
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    claim_no INTEGER NOT NULL,
    elapsed_ms INTEGER NOT NULL CHECK (elapsed_ms >= 0),
    outcome TEXT NOT NULL CHECK (outcome IN
        ('accepted', 'stale', 'invalid', 'error', 'quota_exhausted', 'login_required')),
    PRIMARY KEY (job_id, claim_no)
);

ALTER TABLE job_pauses ADD COLUMN notified INTEGER NOT NULL DEFAULT 0 CHECK (notified IN (0,1));
