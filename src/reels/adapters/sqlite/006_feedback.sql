-- Позиция опроса сохраняется, в журнал не переносим тексты сообщений и кнопок.
ALTER TABLE bot_updates RENAME TO old_bot_updates;
CREATE TABLE bot_updates (
    id INTEGER PRIMARY KEY,
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    update_id INTEGER NOT NULL CHECK (update_id >= 0),
    command TEXT CHECK (command IN
        ('status', 'pause', 'resume', 'help', 'pair', 'review', 'example', 'feedback')),
    received_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (bot_id, update_id)
);
INSERT INTO bot_updates SELECT id, bot_id, update_id, command, received_at FROM old_bot_updates;
DROP TABLE old_bot_updates;
CREATE INDEX bot_position ON bot_updates(bot_id, id);

-- Пример по ссылке может появиться раньше первого показа. Сборщик его ещё не видел.
CREATE TABLE feedback_items (
    id INTEGER PRIMARY KEY,
    recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
    reel_code TEXT NOT NULL COLLATE BINARY CHECK (
        length(reel_code) BETWEEN 1 AND 128 AND reel_code NOT GLOB '*[^a-zA-Z0-9_-]*'
        AND lower(reel_code) NOT IN ('audio', 'create', 'templates')
    ),
    origin TEXT NOT NULL CHECK (origin IN ('delivery', 'example', 'review')),
    note TEXT CHECK (note IS NULL OR (length(note) BETWEEN 1 AND 300 AND origin = 'example')),
    UNIQUE (recipient_id, reel_code)
);
-- Старые карточки можно оценить по запросу, без повторного запуска отправителя.
INSERT INTO feedback_items(recipient_id, reel_code, origin)
    SELECT recipient_id, reel_code, 'delivery' FROM deliveries WHERE state = 'sent' ORDER BY id;

-- Кнопки действуют только на своём сообщении после подтверждения sendMessage.
CREATE TABLE feedback_messages (
    button_key TEXT PRIMARY KEY NOT NULL CHECK (length(button_key) = 20),
    item_id INTEGER NOT NULL REFERENCES feedback_items(id),
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    message_id INTEGER NOT NULL CHECK (message_id > 0),
    UNIQUE (item_id, bot_id, message_id)
);

-- Уточнение причины тоже записываем отдельным событием. Историю не переписываем.
CREATE TABLE feedback_events (
    id INTEGER PRIMARY KEY,
    item_id INTEGER NOT NULL REFERENCES feedback_items(id),
    update_row INTEGER NOT NULL UNIQUE REFERENCES bot_updates(id),
    rating TEXT NOT NULL CHECK (rating IN ('yes', 'no', 'unsure')),
    reason TEXT CHECK (reason IS NULL OR (rating = 'no' AND reason IN ('plot', 'style', 'views', 'seen')))
);
CREATE INDEX feedback_history ON feedback_events(item_id, id DESC);

CREATE VIEW current_feedback AS
    SELECT i.*, e.id AS event_id, e.rating, e.reason,
           EXISTS(SELECT 1 FROM captures c WHERE c.reel_code = i.reel_code) AS has_capture,
           CASE WHEN e.rating = 'yes' THEN 1
                WHEN e.rating = 'no' AND (e.reason IS NULL OR e.reason IN ('plot', 'style'))
                THEN -1 END AS content_signal
    FROM feedback_items i LEFT JOIN feedback_events e
      ON e.id = (SELECT max(h.id) FROM feedback_events h WHERE h.item_id = i.id);
