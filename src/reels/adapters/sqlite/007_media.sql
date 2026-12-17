-- Признаки и история захвата живут дольше самих файлов.
CREATE TABLE media_features (
    capture_id TEXT PRIMARY KEY NOT NULL REFERENCES captures(id),
    version TEXT NOT NULL,
    caption_vector BLOB,
    video_frames INTEGER NOT NULL CHECK (video_frames >= 0),
    audio_available INTEGER NOT NULL CHECK (audio_available IN (0, 1)),
    files_state TEXT NOT NULL DEFAULT 'ready' CHECK (files_state IN ('ready', 'deleting', 'deleted'))
);

CREATE TABLE media_frames (
    capture_id TEXT NOT NULL REFERENCES media_features(capture_id),
    number INTEGER NOT NULL CHECK (number BETWEEN 1 AND 6),
    vector BLOB NOT NULL,
    PRIMARY KEY (capture_id, number),
    FOREIGN KEY (capture_id, number) REFERENCES artifacts(capture_id, number)
);

-- Время и номер берём из реестра, даже если исходник уже удалён.
CREATE VIEW prepared_frames AS
    SELECT f.capture_id, f.number, a.time_ms, f.vector
    FROM media_frames f JOIN artifacts a USING (capture_id, number);

-- Ошибки остаются в очереди. Пустой результат возможен только после успешной проверки.
CREATE TABLE transcripts (
    job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
    capture_id TEXT NOT NULL REFERENCES media_features(capture_id),
    version TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('speech', 'silence', 'no_speech', 'unavailable')),
    segments TEXT NOT NULL,
    UNIQUE (capture_id, version),
    CHECK ((status = 'speech') = (segments != '[]'))
);

CREATE INDEX jobs_by_reel ON jobs(reel_code, state);
