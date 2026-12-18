-- Версия описывает набор пригодных примеров одного получателя и правила сравнения.
CREATE TABLE preference_versions (
    id INTEGER PRIMARY KEY,
    recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
    rules TEXT NOT NULL,
    features TEXT NOT NULL,
    fingerprint TEXT NOT NULL CHECK (length(fingerprint) = 64),
    created_at INTEGER NOT NULL DEFAULT (unixepoch())
);
CREATE INDEX latest_preferences ON preference_versions(recipient_id, id DESC);

-- Оценка и причина неизменяемы в feedback_events. Заметку можно исправить отдельно.
CREATE TABLE preference_examples (
    version_id INTEGER NOT NULL REFERENCES preference_versions(id),
    capture_id TEXT NOT NULL REFERENCES media_features(capture_id),
    event_id INTEGER NOT NULL REFERENCES feedback_events(id),
    note TEXT,
    PRIMARY KEY (version_id, capture_id),
    UNIQUE (version_id, event_id)
);

CREATE TABLE preference_decisions (
    version_id INTEGER NOT NULL REFERENCES preference_versions(id),
    capture_id TEXT NOT NULL REFERENCES media_features(capture_id),
    action TEXT NOT NULL CHECK (action IN ('review', 'select', 'skip')),
    reason TEXT NOT NULL CHECK (
        (action = 'review' AND reason IN ('cold_start', 'explore')) OR
        (action = 'select' AND reason = 'similar') OR
        (action = 'skip' AND reason IN ('weak', 'contrast'))
    ),
    positive_id TEXT,
    positive_score REAL CHECK (positive_score BETWEEN -1 AND 1),
    negative_id TEXT,
    negative_score REAL CHECK (negative_score BETWEEN -1 AND 1),
    speech_job_id INTEGER REFERENCES jobs(id),
    PRIMARY KEY (version_id, capture_id),
    FOREIGN KEY (version_id, positive_id) REFERENCES preference_examples(version_id, capture_id),
    FOREIGN KEY (version_id, negative_id) REFERENCES preference_examples(version_id, capture_id),
    CHECK ((positive_id IS NULL) = (positive_score IS NULL)),
    CHECK ((negative_id IS NULL) = (negative_score IS NULL)),
    CHECK ((positive_id IS NULL) = (reason = 'cold_start')),
    CHECK (positive_id != capture_id AND negative_id != capture_id),
    CHECK ((action = 'select') = (speech_job_id IS NOT NULL))
);
CREATE UNIQUE INDEX one_exploration ON preference_decisions(version_id) WHERE reason = 'explore';
