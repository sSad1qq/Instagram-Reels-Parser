-- На первом запуске не догоняем расписание за дни до его включения.
CREATE TABLE runtime_schedule (
    kind TEXT PRIMARY KEY CHECK (kind IN ('collector', 'digest')),
    schedule TEXT NOT NULL,
    since TEXT NOT NULL,
    slot TEXT
);

-- Сеанс может прерваться между показами. Прогресс хранится в самих shows.
CREATE TABLE runtime_sessions (
    slot TEXT PRIMARY KEY NOT NULL,
    session_id TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL CHECK (size BETWEEN 1 AND 50)
);

-- Не сбрасывать порог возврата при перезапуске сборщика.
CREATE TABLE runtime_pressure (
    resource TEXT PRIMARY KEY CHECK (resource IN ('queue', 'files')),
    required INTEGER NOT NULL DEFAULT 0 CHECK (required >= 0)
);

-- Следующая подтверждённая запись снимает паузу вместе с отметкой об уведомлении.
CREATE TABLE runtime_source_notice (
    pause_id INTEGER PRIMARY KEY REFERENCES collector_pause(id) ON DELETE CASCADE
);

-- Резервируем вызов до выхода в сеть. При аварии не возвращаем спорный расход.
CREATE TABLE runtime_calls (
    job_id INTEGER NOT NULL REFERENCES jobs(id),
    claim_no INTEGER NOT NULL,
    day TEXT NOT NULL,
    PRIMARY KEY (job_id, claim_no)
);
CREATE INDEX runtime_daily_calls ON runtime_calls(day);

-- Только служебные коды событий и числовые показатели, без содержимого роликов.
CREATE TABLE runtime_events (
    id INTEGER PRIMARY KEY,
    created_at INTEGER NOT NULL DEFAULT (unixepoch()),
    run_id TEXT NOT NULL,
    component TEXT NOT NULL,
    event TEXT NOT NULL,
    counters TEXT NOT NULL
);
CREATE INDEX runtime_component ON runtime_events(component, id);
