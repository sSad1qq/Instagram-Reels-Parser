-- Время в миллисекундах от начала эпохи Unix, общее для всех процессов.
CREATE TABLE jobs (
    id INTEGER PRIMARY KEY,
    stage TEXT NOT NULL CHECK (length(trim(stage)) > 0),
    reel_code TEXT NOT NULL REFERENCES publications(reel_code),
    input_hash TEXT NOT NULL CHECK (length(input_hash) = 64),
    inputs TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('pending', 'running', 'done', 'review', 'needs_capture')),
    available_at_ms INTEGER,
    lease_until_ms INTEGER,
    -- Номер выдачи никогда не сбрасываем, даже если попытку вернули при паузе.
    claim_no INTEGER NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND claim_no),
    result_id TEXT,
    reason TEXT,
    UNIQUE (stage, reel_code, input_hash),
    CHECK ((state = 'pending') = (available_at_ms IS NOT NULL)),
    CHECK ((state = 'running') = (lease_until_ms IS NOT NULL)),
    CHECK (state != 'running' OR attempts > 0),
    CHECK ((state = 'done') = (result_id IS NOT NULL)),
    CHECK (state NOT IN ('review', 'needs_capture') OR reason IS NOT NULL)
);

CREATE INDEX jobs_ready ON jobs(stage, available_at_ms, id) WHERE state = 'pending';
CREATE INDEX jobs_expired ON jobs(lease_until_ms) WHERE state = 'running';

CREATE TABLE job_pauses (
    stage TEXT PRIMARY KEY NOT NULL,
    reason TEXT NOT NULL CHECK (reason IN ('login_required', 'quota_exhausted'))
);
