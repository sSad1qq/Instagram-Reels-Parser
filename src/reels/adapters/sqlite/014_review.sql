-- Только последняя подтверждённая карточка ручной проверки продолжает очередь.
-- У старых карточек, примеров и рассылки по-прежнему можно менять оценки.
CREATE TABLE active_reviews (
    bot_id INTEGER NOT NULL CHECK (bot_id > 0),
    recipient_id INTEGER NOT NULL CHECK (recipient_id > 0),
    button_key TEXT NOT NULL UNIQUE REFERENCES feedback_messages(button_key),
    PRIMARY KEY (bot_id, recipient_id)
);
