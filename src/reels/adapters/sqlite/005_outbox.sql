-- Одно одобрение на пару получатель + публикация, в том числе после смены правил.
CREATE TABLE deliveries (
    id INTEGER PRIMARY KEY,
    recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
    reel_code TEXT NOT NULL REFERENCES publications(reel_code),
    show_id INTEGER NOT NULL REFERENCES shows(id),
    card_text TEXT NOT NULL CHECK (length(card_text) BETWEEN 1 AND 4096),
    state TEXT NOT NULL CHECK (state IN ('pending', 'sending', 'sent', 'failed', 'unknown')),
    attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    available_at_ms INTEGER,
    message_id INTEGER CHECK (message_id > 0),
    confirmed_by_owner INTEGER NOT NULL DEFAULT 0 CHECK (confirmed_by_owner IN (0, 1)),
    UNIQUE (recipient_id, reel_code),
    CHECK ((state = 'pending') = (available_at_ms IS NOT NULL)),
    CHECK (state = 'pending' OR attempts > 0),
    CHECK ((state = 'sent') = ((message_id IS NOT NULL) + confirmed_by_owner))
);
CREATE INDEX deliveries_ready ON deliveries(recipient_id, state, available_at_ms, id);

-- Номер попытки никогда не сбрасываем. Решение владельца не стирает исход попытки.
CREATE TABLE delivery_attempts (
    delivery_id INTEGER NOT NULL REFERENCES deliveries(id),
    number INTEGER NOT NULL CHECK (number > 0),
    started_at_ms INTEGER NOT NULL,
    finished_at_ms INTEGER,
    outcome TEXT CHECK (outcome IN ('sent', 'rate_limited', 'rejected', 'unknown', 'interrupted')),
    review_key TEXT NOT NULL UNIQUE,
    decision TEXT CHECK (decision IN ('sent', 'retry')),
    reviewed_at_ms INTEGER,
    PRIMARY KEY (delivery_id, number),
    CHECK ((finished_at_ms IS NULL) = (outcome IS NULL)),
    CHECK ((decision IS NULL) = (reviewed_at_ms IS NULL)),
    CHECK (decision IS NULL OR (outcome IS NOT NULL AND (
        outcome IN ('unknown', 'interrupted') OR (outcome = 'rejected' AND decision = 'retry')
    )))
);

-- Расширяем список команд, сохраняя порядок и позицию опроса каждого бота.
ALTER TABLE bot_updates RENAME TO old_bot_updates;
CREATE TABLE bot_updates (
    id INTEGER PRIMARY KEY,
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    update_id INTEGER NOT NULL CHECK (update_id >= 0),
    command TEXT CHECK (command IN ('status', 'pause', 'resume', 'help', 'pair', 'review')),
    received_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (bot_id, update_id)
);
INSERT INTO bot_updates SELECT id, bot_id, update_id, command, received_at FROM old_bot_updates;
DROP TABLE old_bot_updates;
CREATE INDEX bot_position ON bot_updates(bot_id, id);
