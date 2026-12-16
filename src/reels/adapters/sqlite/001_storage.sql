-- Публикация помнит первую ссылку. У каждого показа остаётся своя.
CREATE TABLE publications (
    reel_code TEXT PRIMARY KEY NOT NULL COLLATE BINARY,
    source_url TEXT NOT NULL
);

CREATE TABLE shows (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL CHECK (length(trim(session_id)) > 0),
    position INTEGER NOT NULL CHECK (position >= 1),
    reel_code TEXT REFERENCES publications(reel_code),
    observed_at TEXT,
    source_url TEXT,
    caption TEXT,
    published_at TEXT,
    skip_reason TEXT,
    playing INTEGER CHECK (playing IN (0, 1)),
    different_frames INTEGER CHECK (different_frames IN (0, 1)),
    audio TEXT CHECK (audio IN ('decoded', 'track', 'unknown')),
    UNIQUE (session_id, position),
    CHECK (
        (reel_code IS NOT NULL AND observed_at IS NOT NULL AND source_url IS NOT NULL
         AND skip_reason IS NULL)
        OR
        (reel_code IS NULL AND observed_at IS NULL AND source_url IS NULL
         AND caption IS NULL AND published_at IS NULL
         AND skip_reason IS NOT NULL AND length(trim(skip_reason)) > 0)
    )
);
CREATE INDEX shows_by_reel ON shows(reel_code, observed_at);

-- Порядок нужен для привязки счётчика из профиля конкретного соавтора.
CREATE TABLE show_authors (
    show_id INTEGER NOT NULL REFERENCES shows(id),
    author_index INTEGER NOT NULL CHECK (author_index >= 0),
    username TEXT NOT NULL,
    PRIMARY KEY (show_id, author_index)
);

CREATE VIEW publication_authors AS
    SELECT DISTINCT s.reel_code, a.username
    FROM shows AS s JOIN show_authors AS a ON a.show_id = s.id;

-- Строка появляется только для прочитанного счётчика, включая точный ноль.
CREATE TABLE measurements (
    show_id INTEGER NOT NULL REFERENCES shows(id),
    field TEXT NOT NULL CHECK (field IN ('views', 'likes', 'comments', 'reposts', 'shares')),
    measured_at TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source = 'feed' OR (source = 'profile' AND field = 'views')),
    raw TEXT NOT NULL,
    value INTEGER NOT NULL CHECK (value >= 0),
    rounded INTEGER NOT NULL CHECK (rounded IN (0, 1)),
    PRIMARY KEY (show_id, field, measured_at)
);

-- Дополнительная проверка может не дать ни даты, ни просмотров.
CREATE TABLE detail_checks (
    show_id INTEGER PRIMARY KEY REFERENCES shows(id),
    post_time TEXT,
    post_checked_at TEXT,
    post_reason TEXT,
    views_checked_at TEXT,
    views_reason TEXT,
    author_index INTEGER,
    pages INTEGER NOT NULL CHECK (pages >= 0),
    scrolls INTEGER NOT NULL CHECK (scrolls >= 0),
    elapsed_ms INTEGER NOT NULL CHECK (elapsed_ms >= 0),
    FOREIGN KEY (show_id, author_index) REFERENCES show_authors(show_id, author_index)
);
