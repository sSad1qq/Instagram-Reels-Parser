-- Пояснение относится к одной версии «Мимо». Заметка к /example остаётся отдельной.
CREATE TABLE feedback_reasons (
    event_id INTEGER PRIMARY KEY REFERENCES feedback_events(id),
    text TEXT NOT NULL CHECK (length(trim(text)) BETWEEN 1 AND 300)
);
CREATE TRIGGER check_feedback_reason BEFORE INSERT ON feedback_reasons
WHEN NOT EXISTS (SELECT 1 FROM feedback_events
                 WHERE id = NEW.event_id AND rating = 'no' AND reason IS NULL)
BEGIN
    SELECT RAISE(ABORT, 'Нет оценки для своей причины');
END;

-- Ответ принимаем лишь на подтверждённый вопрос в том же личном чате.
CREATE TABLE feedback_prompts (
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
    prompt_id INTEGER NOT NULL CHECK (prompt_id > 0),
    button_key TEXT NOT NULL REFERENCES feedback_messages(button_key),
    event_id INTEGER NOT NULL REFERENCES feedback_events(id),
    PRIMARY KEY (bot_id, recipient_id, prompt_id)
);

DROP VIEW current_feedback;
CREATE VIEW current_feedback AS
    SELECT i.*, e.id AS event_id, e.rating,
           CASE WHEN r.text IS NOT NULL THEN 'custom' ELSE e.reason END AS reason,
           r.text AS custom_reason,
           EXISTS(SELECT 1 FROM captures c WHERE c.reel_code = i.reel_code) AS has_capture,
           CASE WHEN e.rating = 'yes' THEN 1
                WHEN e.rating = 'no' AND (e.reason IS NULL OR e.reason IN ('plot', 'style'))
                THEN -1 END AS content_signal
    FROM feedback_items i LEFT JOIN feedback_events e
      ON e.id = (SELECT max(h.id) FROM feedback_events h WHERE h.item_id = i.id)
    LEFT JOIN feedback_reasons r ON r.event_id = e.id;

-- Прежнее ограничение source_schema <= 12 мешало сохранять новые резервные копии.
ALTER TABLE recovery_hold RENAME TO old_recovery_hold;
CREATE TABLE recovery_hold (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    created_at TEXT NOT NULL,
    source_schema INTEGER NOT NULL CHECK (source_schema >= 1),
    trial TEXT,
    restore_id TEXT CHECK (restore_id IS NULL OR length(restore_id) = 32)
);
INSERT INTO recovery_hold SELECT * FROM old_recovery_hold;
DROP TABLE old_recovery_hold;
