-- Одно задание на первую запись ролика. Повторные замеры остаются в shows.
CREATE TABLE captures (
    id TEXT PRIMARY KEY NOT NULL CHECK (length(id) = 32),
    reel_code TEXT NOT NULL UNIQUE REFERENCES publications(reel_code),
    show_id INTEGER NOT NULL UNIQUE REFERENCES shows(id),
    job_id INTEGER NOT NULL UNIQUE REFERENCES jobs(id),
    has_audio INTEGER CHECK (has_audio IN (0, 1)),
    keep_until TEXT NOT NULL
);

CREATE TABLE artifacts (
    capture_id TEXT NOT NULL REFERENCES captures(id),
    number INTEGER NOT NULL CHECK (number BETWEEN 0 AND 6),
    time_ms INTEGER NOT NULL CHECK (time_ms >= 0),
    size INTEGER NOT NULL CHECK (size > 0),
    sha256 TEXT NOT NULL CHECK (length(sha256) = 64),
    PRIMARY KEY (capture_id, number)
);

-- Пауза источника не останавливает исполнителей уже собранных заданий.
CREATE TABLE collector_pause (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    reason TEXT NOT NULL CHECK (length(reason) > 0)
);
