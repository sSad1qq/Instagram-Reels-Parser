-- Ручная пауза не меняет ограничения источника и обработчиков очереди.
CREATE TABLE control_settings (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    collection_enabled INTEGER NOT NULL CHECK (collection_enabled IN (0, 1))
);
INSERT INTO control_settings VALUES (1, 1);

-- Входящие сообщения, данные отправителя и секреты здесь не хранятся.
CREATE TABLE bot_updates (
    id INTEGER PRIMARY KEY,
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    update_id INTEGER NOT NULL CHECK (update_id >= 0),
    command TEXT CHECK (command IN ('status', 'pause', 'resume', 'help', 'pair')),
    received_at INTEGER NOT NULL DEFAULT (unixepoch()),
    UNIQUE (bot_id, update_id)
);
CREATE INDEX bot_position ON bot_updates(bot_id, id);
