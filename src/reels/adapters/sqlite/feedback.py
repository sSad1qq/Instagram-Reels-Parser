"""Одна история на владельца и код Reel, включая оценки с разных карточек."""

import secrets
import sqlite3
import unicodedata
from typing import Literal

from reels.adapters.instagram.fields import reel_code, reel_url
from reels.adapters.sqlite.database import require_active, transaction
from reels.adapters.sqlite.feed import next_feed_show
from reels.adapters.sqlite.storage import latest_views, publication_time
from reels.application.feedback import (
    EXAMPLE_HINT,
    RATINGS,
    REASON_LIMIT,
    REASONS,
    REVIEW_HINT,
    Answer,
    Card,
    Choice,
    Request,
    description,
)
from reels.application.text import publication_line, shorten, units, views_line

# Схема 15 связывает каждую оценку с записью журнала bot_updates. Для локальных
# решений выделен отдельный канал с 17 цифрами. Telegram.__init__ допускает до 16,
# поэтому позиция опроса любого подключённого бота остаётся прежней.
LOCAL_FEEDBACK_SOURCE = 10**16


def _card(row: sqlite3.Row, key: str, *, in_review: bool = False) -> Card:
    return Card(
        key, row["reel_code"], row["rating"], row["reason"], row["event_id"] or 0, in_review
    )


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

    def request_review(self, show_id: int) -> str:
        """Вход для ручного отбора и будущих решений «на проверку»."""
        with transaction(self.db):
            row = self.db.execute(
                "SELECT reel_code, source_url FROM shows WHERE id=? AND reel_code IS NOT NULL",
                (show_id,),
            ).fetchone()
            if not row or reel_code(row["source_url"]) != row["reel_code"]:
                raise ValueError("Для проверки нужен подтверждённый показ Reel")
            self.add(row["reel_code"], "review")
            return str(row["reel_code"])

    def reject_local(self, show_id: int) -> int:
        """Прямой отказ владельца без запроса к Telegram, сообщения и кнопок."""
        if type(show_id) is not int or not 0 < show_id < 2**63:
            raise ValueError("Нужен положительный номер показа")
        with transaction(self.db):
            require_active(self.db)
            code = self.request_review(show_id)
            if not self.db.execute(
                "SELECT 1 FROM captures WHERE show_id=? AND reel_code=?", (show_id, code)
            ).fetchone():
                raise ValueError("Для локальной оценки нужен исходный показ с захватом")
            row = self.current(code)
            assert row
            if row["rating"] == "no":
                return int(row["event_id"])
            if row["rating"] is not None:
                raise ValueError("У этого ролика уже есть другая оценка владельца")

            source = self.db.execute(
                """INSERT INTO bot_updates(bot_id, update_id, command)
                   SELECT ?, coalesce(max(update_id), 0) + 1, 'feedback'
                   FROM bot_updates WHERE bot_id=?""",
                (LOCAL_FEEDBACK_SOURCE, LOCAL_FEEDBACK_SOURCE),
            ).lastrowid
            revision = self.db.execute(
                "INSERT INTO feedback_events(item_id, update_row, rating) VALUES (?, ?, 'no')",
                (row["id"], source),
            ).lastrowid
            assert revision
            return revision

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
        with transaction(self.db):
            row = self.current(card.code)
            if not row:
                raise ValueError("Не найден ролик для оценки")
            self.db.execute(
                """INSERT INTO feedback_messages(button_key, item_id, bot_id, message_id)
                   VALUES (?, ?, ?, ?)""",
                (card.key, row["id"], bot_id, message_id),
            )
            if card.in_review:
                self.db.execute(
                    """INSERT INTO active_reviews(bot_id, recipient_id, button_key)
                       VALUES (?, ?, ?) ON CONFLICT(bot_id, recipient_id)
                       DO UPDATE SET button_key = excluded.button_key""",
                    (bot_id, self.owner, card.key),
                )

    def _advance(self, bot_id: int, key: str, item_id: int) -> int | None:
        """Одно продолжение на карточку, в той же транзакции, что и оценка."""
        removed = self.db.execute(
            "DELETE FROM active_reviews WHERE bot_id = ? AND recipient_id = ? AND button_key = ?",
            (bot_id, self.owner, key),
        )
        return item_id if removed.rowcount else None

    def bind_prompt(self, card: Card, bot_id: int, prompt_id: int) -> None:
        """Номер вопроса известен только после успешного sendMessage с ForceReply."""
        self.db.execute(
            """INSERT INTO feedback_prompts(bot_id, recipient_id, prompt_id, button_key, event_id)
               SELECT m.bot_id, i.recipient_id, ?, m.button_key, e.id
               FROM feedback_messages m JOIN feedback_items i ON i.id = m.item_id
               JOIN feedback_events e ON e.item_id = i.id
               WHERE m.button_key = ? AND m.bot_id = ? AND i.recipient_id = ?
                 AND e.id = ? AND e.rating = 'no'""",
            (prompt_id, card.key, bot_id, self.owner, card.revision),
        )

    def prompt(self, bot_id: int, prompt_id: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            """SELECT f.*, p.event_id AS asked_for, m.message_id, m.button_key, m.bot_id
               FROM feedback_prompts p JOIN feedback_messages m
                 ON m.button_key = p.button_key AND m.bot_id = p.bot_id
               JOIN current_feedback f ON f.id = m.item_id AND f.recipient_id = p.recipient_id
               WHERE p.bot_id = ? AND p.recipient_id = ? AND p.prompt_id = ?""",
            (bot_id, self.owner, prompt_id),
        ).fetchone()
        return row

    def explain(self, row: sqlite3.Row, update_row: int, text: str) -> Answer:
        item = row["id"]
        if row["rating"] != "no" or row["event_id"] != row["asked_for"]:
            return Answer(f"Оценка Reel №{item} уже изменилась. Этот ответ не сохранён.")
        reason = " ".join(text.split())
        if (
            not 1 <= len(reason) <= REASON_LIMIT
            or "://" in reason
            or any(unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in reason)
        ):
            return Answer(
                f"Ответь ещё раз на вопрос про Reel №{item}. "
                f"Нужен текст без ссылок, до {REASON_LIMIT} символов."
            )
        key = row["button_key"]
        if row["custom_reason"] == reason:
            return Answer(f"Эта причина для Reel №{item} уже сохранена.", _card(row, key))
        revision = self.db.execute(
            "INSERT INTO feedback_events(item_id, update_row, rating) VALUES (?, ?, 'no')",
            (item, update_row),
        ).lastrowid
        assert revision
        self.db.execute(
            "INSERT INTO feedback_reasons(event_id, text) VALUES (?, ?)", (revision, reason)
        )
        return Answer(
            f"Сохранил причину для Reel №{item}. История — /review history {item}",
            Card(key, row["reel_code"], "no", "custom", revision),
            next_after=self._advance(row["bot_id"], key, item),
        )

    def _next_pending(self, after: int) -> sqlite3.Row | None:
        row: sqlite3.Row | None = self.db.execute(
            """SELECT * FROM current_feedback WHERE recipient_id = ? AND id > ?
               AND (rating IS NULL OR rating = 'unsure') ORDER BY id LIMIT 1""",
            (self.owner, after),
        ).fetchone()
        return row

    def request(self, request: Request) -> Answer:
        if request.action == "help":
            return Answer(f"{EXAMPLE_HINT}\n{REVIEW_HINT}\nИстория — /review history НОМЕР")
        if request.action == "history":
            return self._history(request.item_id, request.cursor)
        if request.action == "feed":
            with transaction(self.db):
                show = next_feed_show(self.db, self.owner)
                if show is None:
                    return Answer(
                        "Новых записей из ленты пока нет. Очередь оценок — /review reels."
                    )
                row = self.current(self.request_review(show))
                assert row
                lines = ["Из ленты Instagram"]
        elif request.action == "example":
            self.add(request.code, "example", request.note)
            row = self.current(request.code)
            assert row
            lines = ["Пример сохранён." if not request.note else "Пример и заметка сохранены."]
        else:
            row = self._next_pending(request.cursor)
            if not row:
                if request.cursor:
                    if self._next_pending(0):
                        return Answer("Дальше роликов нет. Вернуться к отложенным — /review reels.")
                    return Answer("Готово! Все ролики в очереди оценены.")
                return Answer("Нет роликов для проверки. Можно прислать ссылку на Reel.")
            lines = ["Ручная оценка"]
        lines.append(f"Reel №{row['id']} · {row['reel_code']}")
        if request.action in ("reels", "feed"):
            lines.append(views_line(latest_views(self.db, row["reel_code"])))
        lines.append(publication_line(publication_time(self.db, row["reel_code"])))
        if not row["has_capture"]:
            lines.append("Записи в базе пока нет. Для отбора пример ещё не используется.")
        if request.action == "reels":
            lines.append("После оценки пришлю следующий ролик, если он есть в очереди.")
        elif request.action == "feed":
            lines.append("Следующий ролик из ленты — /review feed")
        elif row["rating"]:
            lines.append("Для исправления выбери другую оценку.")
        else:
            lines.append("Посмотри ролик и выбери оценку.")
        return Answer(
            "\n".join(lines), _card(row, secrets.token_hex(10), in_review=request.action == "reels")
        )

    def _history(self, item_id: int, before: int = 0, *, short: bool = False) -> Answer:
        limit = 4 if short else 20
        rows = self.db.execute(
            """SELECT e.id, e.rating, e.reason, r.text, b.bot_id,
                      datetime(b.received_at, 'unixepoch') AS time
               FROM feedback_events e JOIN feedback_items i ON i.id = e.item_id
               JOIN bot_updates b ON b.id = e.update_row
               LEFT JOIN feedback_reasons r ON r.event_id = e.id
               WHERE i.recipient_id = ? AND e.item_id = ? AND (? = 0 OR e.id < ?)
               ORDER BY e.id DESC LIMIT ?""",
            (self.owner, item_id, before, before, limit + 1),
        ).fetchall()
        if not rows:
            return Answer("Нет оценок для показа.", alert=short)
        lines = [f"Reel №{item_id} · сначала новые" + ("" if short else " · UTC")]
        # В уведомлении помещается 200 единиц, в сообщении — 4096 с префиксом теста.
        used = 0
        clipped = False
        for row in rows[:limit]:
            stamp = "" if short else f"{row['time']}  "
            line = stamp + description(row["rating"], row["reason"])
            if row["bot_id"] == LOCAL_FEEDBACK_SOURCE:
                line += " · локально"
            if row["text"]:
                line += " · " + row["text"]
            if short and units(line) > 95:
                line = shorten(line, 95)
                clipped = True
            footer = f"Ещё — /review history {item_id}" + ("" if short else f" {row['id']}")
            if units("\n".join([*lines, line, footer])) > (200 if short else 4000):
                break
            lines.append(line)
            used += 1
        if len(rows) > used or clipped:
            cursor = "" if short else f" {rows[used - 1]['id']}"
            lines.append(f"Ещё — /review history {item_id}{cursor}")
        return Answer("\n".join(lines), alert=short)

    def choose(
        self, bot_id: int, message_id: int, update_row: int, choice: Choice | None
    ) -> Answer:
        invalid = Answer("Кнопка недоступна. Запроси /review reels или пришли ссылку ещё раз.")
        if choice is None:
            return invalid
        row = self.db.execute(
            """SELECT f.*, a.button_key IS NOT NULL AS active
               FROM feedback_messages m JOIN current_feedback f ON f.id = m.item_id
               LEFT JOIN active_reviews a ON a.button_key = m.button_key
                   AND a.bot_id = m.bot_id AND a.recipient_id = f.recipient_id
               WHERE m.button_key = ? AND m.bot_id = ? AND m.message_id = ?
                 AND f.recipient_id = ?""",
            (choice.key, bot_id, message_id, self.owner),
        ).fetchone()
        if not row:
            return invalid
        if choice.action == "history":
            return self._history(row["id"], short=True)
        active = bool(row["active"])
        if choice.action == "skip":
            if not active or row["rating"] not in (None, "unsure"):
                return Answer(
                    "Эта кнопка уже не действует.", _card(row, choice.key, in_review=active)
                )
            return Answer(
                "Пропущено. Оценка не изменилась.",
                _card(row, choice.key),
                next_after=self._advance(bot_id, choice.key, row["id"]),
            )
        reason = None
        if choice.action in REASONS or choice.action == "custom":
            if not row["event_id"]:
                return invalid
            if row["rating"] != "no" or row["event_id"] != choice.revision:
                return Answer(
                    "Оценка уже изменилась. Проверь кнопки.",
                    _card(row, choice.key, in_review=active),
                )
            if choice.action == "custom":
                return Answer(
                    "Ответь на вопрос в чате.",
                    _card(row, choice.key, in_review=active),
                    prompt=(
                        f"Почему Reel №{row['id']} не подходит?\n"
                        f"Ответь на это сообщение без ссылок, до {REASON_LIMIT} символов. "
                        "При оценке похожих роликов Codex сможет учесть твой ответ."
                    ),
                )
            rating, reason = "no", choice.action
        elif choice.action in RATINGS:
            rating = choice.action
            if row["rating"] == rating:
                reason = row["reason"]
        else:
            return invalid
        waiting = active and rating == "no" and reason is None
        advance = self._advance(bot_id, choice.key, row["id"]) if active and not waiting else None
        if (row["rating"], row["reason"]) == (rating, reason):
            return Answer(
                "Уже отмечено — " + description(rating, reason),
                _card(row, choice.key, in_review=waiting),
                next_after=advance,
            )

        revision = self.db.execute(
            """INSERT INTO feedback_events(item_id, update_row, rating, reason)
               VALUES (?, ?, ?, ?)""",
            (row["id"], update_row, rating, reason),
        ).lastrowid
        assert revision
        text = "Сохранено — " + description(rating, reason)
        if waiting:
            text = "Выбери причину или напиши свою, чтобы продолжить."
        elif rating == "no" and not reason:
            text += ". Можешь уточнить причину."
        return Answer(
            text,
            Card(choice.key, row["reel_code"], rating, reason, revision, in_review=waiting),
            next_after=advance,
        )
