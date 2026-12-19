"""Журнал отправок. Потеря подтверждения требует решения владельца."""

import secrets
import sqlite3
from collections.abc import Callable
from time import time_ns

from reels.adapters.instagram.fields import reel_code, reel_url
from reels.adapters.sqlite.database import require_active, transaction
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.storage import load_sample, publication_time
from reels.application.outbox import (
    PAGE_SIZE,
    Decision,
    Delivery,
    Outcome,
    ReviewItem,
    card_text,
)


def _now_ms() -> int:
    return time_ns() // 1_000_000


def _delivery(row: sqlite3.Row) -> Delivery:
    return Delivery(
        id=row["id"],
        recipient_id=row["recipient_id"],
        reel_code=row["reel_code"],
        text=row["card_text"],
        state=row["state"],
        attempts=row["attempts"],
        available_at_ms=row["available_at_ms"],
        message_id=row["message_id"],
        confirmed_by_owner=bool(row["confirmed_by_owner"]),
    )


class Outbox:
    def __init__(
        self, db: sqlite3.Connection, recipient: int, *, clock_ms: Callable[[], int] = _now_ms
    ):
        if type(recipient) is not int or not 0 < recipient < 2**63:
            raise ValueError("Нужен получатель из настроек личного чата")
        self.db = db
        self.recipient = recipient
        self.clock_ms = clock_ms

    def get(self, delivery_id: int) -> Delivery:
        row = self.db.execute(
            "SELECT * FROM deliveries WHERE recipient_id = ? AND id = ?",
            (self.recipient, delivery_id),
        ).fetchone()
        if row is None:
            raise ValueError("Отправка для этого получателя не найдена")
        return _delivery(row)

    def enqueue(self, show_id: int, reason: str, *, trial: str | None = None) -> Delivery:
        """Можно вызвать в одной транзакции с сохранением состава подборки."""
        with transaction(self.db):
            row = self.db.execute(
                "SELECT session_id, position FROM shows WHERE id = ? AND reel_code IS NOT NULL",
                (show_id,),
            ).fetchone()
            if row is None:
                raise ValueError("Не найден подтверждённый показ с этим номером")
            sample = load_sample(self.db, row["session_id"], row["position"])
            assert sample and sample.observation
            obs = sample.observation
            if reel_code(obs.source_url) != obs.reel_code:
                raise ValueError("Ссылка показа не соответствует публикации")
            reel_url(obs.reel_code)
            key = (self.recipient, obs.reel_code)
            published = publication_time(self.db, obs.reel_code)
            text = card_text(sample, reason, trial, published_at=published)
            self.db.execute(
                """INSERT INTO deliveries
                   (recipient_id, reel_code, show_id, card_text, state, available_at_ms)
                   VALUES (?, ?, ?, ?, 'pending', ?)
                   ON CONFLICT(recipient_id, reel_code) DO NOTHING""",
                (*key, show_id, text, self.clock_ms()),
            )
            saved = self.db.execute(
                "SELECT * FROM deliveries WHERE recipient_id = ? AND reel_code = ?", key
            ).fetchone()
            return _delivery(saved)

    def blocked_until_ms(self) -> int | None:
        # Ограничение частоты одного чата учитываем и для остальных его карточек.
        row = self.db.execute(
            """SELECT max(available_at_ms) FROM deliveries WHERE recipient_id = ?
               AND state = 'pending' AND attempts > 0 AND available_at_ms > ?""",
            (self.recipient, self.clock_ms()),
        ).fetchone()
        return int(row[0]) if row[0] is not None else None

    def claim(self, delivery_id: int | None = None) -> Delivery | None:
        """Отдельная фиксация sending до сети. Время само по себе не разрешает повтор."""
        if self.db.in_transaction:
            raise RuntimeError("Выдача отправки требует отдельной транзакции")
        with transaction(self.db):
            require_active(self.db)
            if self.blocked_until_ms() is not None:
                return None
            now = self.clock_ms()
            row = self.db.execute(
                """SELECT id, attempts FROM deliveries
                   WHERE recipient_id = ? AND state = 'pending' AND available_at_ms <= ?
                     AND (? IS NULL OR id = ?)
                   ORDER BY available_at_ms, id LIMIT 1""",
                (self.recipient, now, delivery_id, delivery_id),
            ).fetchone()
            if not row:
                return None
            self.db.execute(
                """UPDATE deliveries SET state = 'sending', attempts = attempts + 1,
                   available_at_ms = NULL WHERE id = ?""",
                (row["id"],),
            )
            self.db.execute(
                """INSERT INTO delivery_attempts(delivery_id, number, started_at_ms, review_key)
                   VALUES (?, ?, ?, ?)""",
                (row["id"], row["attempts"] + 1, now, secrets.token_hex(5)),
            )
            return self.get(row["id"])

    def finish(
        self,
        delivery: Delivery,
        outcome: Outcome,
        *,
        message_id: int | None = None,
        retry_after: int | None = None,
    ) -> Delivery:
        if outcome == "sent":
            if type(message_id) is not int or not 0 < message_id < 2**63:
                raise ValueError("Нет подтверждённого номера сообщения")
        elif message_id is not None:
            raise ValueError("Номер сообщения допустим только при подтверждении")
        if outcome == "rate_limited" and (type(retry_after) is not int or retry_after <= 0):
            raise ValueError("Не задана задержка перед повтором")
        state = {
            "sent": "sent",
            "rate_limited": "pending",
            "rejected": "failed",
            "unknown": "unknown",
            "interrupted": "unknown",
        }[outcome]
        with transaction(self.db):
            if delivery.state != "sending" or self.get(delivery.id) != delivery:
                raise ValueError("Попытка отправки больше не активна")
            now = self.clock_ms()
            available = now + (retry_after or 0) * 1000 if state == "pending" else None
            self.db.execute(
                """UPDATE deliveries SET state = ?, available_at_ms = ?, message_id = ?
                   WHERE id = ?""",
                (state, available, message_id, delivery.id),
            )
            updated = self.db.execute(
                """UPDATE delivery_attempts SET finished_at_ms = ?, outcome = ?
                   WHERE delivery_id = ? AND number = ? AND outcome IS NULL""",
                (now, outcome, delivery.id, delivery.attempts),
            )
            if updated.rowcount != 1:
                raise ValueError("В журнале отсутствует активная попытка")
            if outcome == "sent":
                Feedback(self.db, self.recipient).add(delivery.reel_code, "delivery")
            return self.get(delivery.id)

    def recover(self) -> int:
        """Только под блокировкой отправителя, после остановки предыдущего процесса."""
        with transaction(self.db):
            rows = self.db.execute(
                "SELECT * FROM deliveries WHERE recipient_id = ? AND state = 'sending'",
                (self.recipient,),
            ).fetchall()
            for row in rows:
                self.finish(_delivery(row), "interrupted")
            return len(rows)

    def to_review(self, after: int = 0) -> list[ReviewItem]:
        rows = self.db.execute(
            """SELECT d.id, d.reel_code, d.attempts, a.outcome, a.review_key
               FROM deliveries d JOIN delivery_attempts a
                 ON d.id = a.delivery_id AND a.number = d.attempts
               WHERE d.recipient_id = ? AND d.state IN ('unknown', 'failed') AND d.id > ?
               ORDER BY d.id LIMIT ?""",
            (self.recipient, after, PAGE_SIZE + 1),
        )
        return [
            ReviewItem(
                r["id"], r["attempts"], reel_url(r["reel_code"]), r["outcome"], r["review_key"]
            )
            for r in rows
        ]

    def resolve(self, key: str, decision: Decision) -> bool:
        """Старый ключ не может разрешить ещё один повтор или изменить другую попытку."""
        with transaction(self.db):
            row = self.db.execute(
                """SELECT d.id, d.state, d.reel_code FROM deliveries d JOIN delivery_attempts a
                     ON a.delivery_id = d.id AND a.number = d.attempts
                   WHERE d.recipient_id = ? AND a.review_key = ? AND a.decision IS NULL
                     AND d.state IN ('unknown', 'failed')""",
                (self.recipient, key),
            ).fetchone()
            if row is None or (row["state"] == "failed" and decision != "retry"):
                return False
            now = self.clock_ms()
            self.db.execute(
                "UPDATE delivery_attempts SET decision = ?, reviewed_at_ms = ? "
                "WHERE review_key = ?",
                (decision, now, key),
            )
            confirmed = decision == "sent"
            if confirmed:
                Feedback(self.db, self.recipient).add(row["reel_code"], "delivery")
            self.db.execute(
                """UPDATE deliveries SET state = ?, available_at_ms = ?, confirmed_by_owner = ?
                   WHERE id = ?""",
                (
                    "sent" if confirmed else "pending",
                    None if confirmed else now,
                    confirmed,
                    row["id"],
                ),
            )
            return True
