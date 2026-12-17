"""Одна история на владельца и код Reel, включая оценки с разных карточек."""

import secrets
import sqlite3
from typing import Literal

from reels.adapters.instagram.fields import reel_code, reel_url
from reels.adapters.sqlite.database import transaction
from reels.application.feedback import (
    EXAMPLE_HINT,
    RATINGS,
    REASONS,
    REVIEW_HINT,
    Answer,
    Card,
    Choice,
    Request,
    description,
)


def _card(row: sqlite3.Row, key: str) -> Card:
    return Card(key, row["reel_code"], row["rating"], row["reason"], row["event_id"] or 0)


class Feedback:
    def __init__(self, db: sqlite3.Connection, owner: int):
        self.db = db
        self.owner = owner

    def add(
        self, code: str, origin: Literal["example", "delivery", "review"], note: str | None = None
    ) -> None:
        reel_url(code)
        self.db.execute(
            """INSERT INTO feedback_items(recipient_id, reel_code, origin, note)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(recipient_id, reel_code) DO UPDATE SET
                 origin = 'example', note = coalesce(excluded.note, feedback_items.note)
               WHERE excluded.origin = 'example'""",
            (self.owner, code, origin, note),
        )

    def request_review(self, show_id: int) -> None:
        """Вход для ручного отбора и будущих решений «на проверку»."""
        with transaction(self.db):
            row = self.db.execute(
                "SELECT reel_code, source_url FROM shows WHERE id=? AND reel_code IS NOT NULL",
                (show_id,),
            ).fetchone()
            if not row or reel_code(row["source_url"]) != row["reel_code"]:
                raise ValueError("Для проверки нужен подтверждённый показ Reel")
            self.add(row["reel_code"], "review")

    def current(self, code: str) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            "SELECT * FROM current_feedback WHERE recipient_id = ? AND reel_code = ?",
            (self.owner, code),
        ).fetchone()
        return row

    def card(self, code: str) -> Card:
        key = secrets.token_hex(10)
        row = self.current(code)
        return _card(row, key) if row else Card(key, code)

    def bind(self, card: Card, bot_id: int, message_id: int) -> None:
        """Вызывать только после подтверждения чата и номера сообщения."""
        row = self.current(card.code)
        if not row:
            raise ValueError("Не найден ролик для оценки")
        self.db.execute(
            """INSERT INTO feedback_messages(button_key, item_id, bot_id, message_id)
               VALUES (?, ?, ?, ?)""",
            (card.key, row["id"], bot_id, message_id),
        )

    def request(self, request: Request) -> Answer:
        if request.action == "help":
            return Answer(f"{EXAMPLE_HINT}\n{REVIEW_HINT}\nИстория — /review history НОМЕР")
        if request.action == "history":
            return self._history(request.item_id, request.cursor)
        if request.action == "example":
            self.add(request.code, "example", request.note)
            row = self.current(request.code)
            assert row
            lines = ["Пример сохранён." if not request.note else "Пример и заметка сохранены."]
        else:
            rows = self.db.execute(
                """SELECT * FROM current_feedback WHERE recipient_id = ? AND id > ?
                   AND (rating IS NULL OR rating = 'unsure') ORDER BY id LIMIT 2""",
                (self.owner, request.cursor),
            ).fetchall()
            if not rows:
                return Answer("Нет роликов для проверки. Можно прислать ссылку на Reel.")
            row = rows[0]
            lines = ["Ручная оценка"]
            if len(rows) > 1:
                lines.append(f"Следующий — /review reels {row['id']}")
        lines.append(f"Reel №{row['id']} · {row['reel_code']}")
        if not row["has_capture"]:
            lines.append("Записи в базе пока нет. Для отбора пример ещё не используется.")
        if row["rating"]:
            lines.append("Для исправления выбери другую оценку.")
        else:
            lines.append("Открой ролик и выбери оценку.")
        return Answer("\n".join(lines), _card(row, secrets.token_hex(10)))

    def _history(self, item_id: int, before: int = 0, *, short: bool = False) -> Answer:
        limit = 4 if short else 20
        rows = self.db.execute(
            """SELECT e.id, e.rating, e.reason, datetime(b.received_at, 'unixepoch') AS time
               FROM feedback_events e JOIN feedback_items i ON i.id = e.item_id
               JOIN bot_updates b ON b.id = e.update_row
               WHERE i.recipient_id = ? AND e.item_id = ? AND (? = 0 OR e.id < ?)
               ORDER BY e.id DESC LIMIT ?""",
            (self.owner, item_id, before, before, limit + 1),
        ).fetchall()
        if not rows:
            return Answer("Нет оценок для показа.", alert=short)
        lines = [f"Reel №{item_id} · сначала новые" + ("" if short else " · UTC")]
        for row in rows[:limit]:
            stamp = "" if short else f"{row['time']}  "
            lines.append(stamp + description(row["rating"], row["reason"]))
        if len(rows) > limit:
            cursor = "" if short else f" {rows[limit - 1]['id']}"
            lines.append(f"Ещё — /review history {item_id}{cursor}")
        return Answer("\n".join(lines), alert=short)

    def choose(
        self, bot_id: int, message_id: int, update_row: int, choice: Choice | None
    ) -> Answer:
        invalid = Answer("Кнопка недоступна. Запроси /review reels или пришли ссылку ещё раз.")
        if choice is None:
            return invalid
        row = self.db.execute(
            """SELECT f.* FROM feedback_messages m JOIN current_feedback f ON f.id = m.item_id
               WHERE m.button_key = ? AND m.bot_id = ? AND m.message_id = ?
                 AND f.recipient_id = ?""",
            (choice.key, bot_id, message_id, self.owner),
        ).fetchone()
        if not row:
            return invalid
        if choice.action == "history":
            return self._history(row["id"], short=True)
        reason = None
        if choice.action in REASONS:
            if not row["event_id"]:
                return invalid
            if row["rating"] != "no" or row["event_id"] != choice.revision:
                return Answer("Оценка уже изменилась. Проверь кнопки.", _card(row, choice.key))
            rating, reason = "no", choice.action
        elif choice.action in RATINGS:
            rating = choice.action
            if row["rating"] == rating:
                reason = row["reason"]
        else:
            return invalid
        if (row["rating"], row["reason"]) == (rating, reason):
            return Answer("Уже отмечено — " + description(rating, reason), _card(row, choice.key))

        revision = self.db.execute(
            """INSERT INTO feedback_events(item_id, update_row, rating, reason)
               VALUES (?, ?, ?, ?)""",
            (row["id"], update_row, rating, reason),
        ).lastrowid
        assert revision
        text = "Сохранено — " + description(rating, reason)
        if rating == "no" and not reason:
            text += ". Можешь уточнить причину."
        return Answer(text, Card(choice.key, row["reel_code"], rating, reason, revision))
