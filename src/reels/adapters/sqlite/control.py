"""Входящие события и флаг сбора фиксируются одной короткой транзакцией."""

import sqlite3
from datetime import UTC, datetime

from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.outbox import Outbox
from reels.application.control import Command, Status
from reels.application.feedback import REVIEW_HINT, Answer, Choice, Request
from reels.application.outbox import Review, review_text


def collection_enabled(db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT collection_enabled FROM control_settings WHERE id = 1").fetchone()
    if not row:
        raise ValueError("Отсутствуют настройки сбора")
    return bool(row[0])


def _status(db: sqlite3.Connection, owner: int | None) -> Status:
    pause = db.execute("SELECT reason FROM collector_pause WHERE id = 1").fetchone()
    total, valid, unique, last = db.execute(
        "SELECT count(*), count(reel_code), count(DISTINCT reel_code), max(observed_at) FROM shows"
    ).fetchone()
    return Status(
        enabled=collection_enabled(db),
        source_pause=pause[0] if pause else None,
        shows=total,
        unique=unique,
        skipped=total - valid,
        last=datetime.fromisoformat(last).astimezone(UTC) if last else None,
        jobs=dict(db.execute("SELECT state, count(*) FROM jobs GROUP BY state")),
        paused_stages=db.execute("SELECT count(*) FROM job_pauses").fetchone()[0],
        judge_pause=JobQueue(db).pause_reason("judge"),
        judge_calls=db.execute(
            """SELECT count(*) FROM judge_calls l JOIN jobs j ON j.id = l.job_id
               JOIN preference_versions v ON v.id = CAST(json_extract(j.inputs,'$.preferences')
                                                          AS INTEGER)
               WHERE ? IS NULL OR v.recipient_id = ?""",
            (owner, owner),
        ).fetchone()[0],
        deliveries=dict(
            db.execute(
                """SELECT state, count(*) FROM deliveries
                   WHERE ? IS NULL OR recipient_id = ? GROUP BY state""",
                (owner, owner),
            )
        ),
        ratings=dict(
            db.execute(
                """SELECT coalesce(rating, 'unrated'), count(*) FROM current_feedback
                   WHERE ? IS NULL OR recipient_id = ? GROUP BY rating""",
                (owner, owner),
            )
        ),
    )


def take_judge_notice(db: sqlite3.Connection) -> str | None:
    """Резервируем одно уведомление. При потере подтверждения остаётся /status."""
    with transaction(db):
        row = db.execute(
            """UPDATE job_pauses SET notified=1 WHERE stage='judge' AND notified=0
               RETURNING reason"""
        ).fetchone()
        return row[0] if row else None


def _apply(db: sqlite3.Connection, command: Command, owner: int | None = None) -> Status:
    if command in ("pause", "resume"):
        db.execute(
            "UPDATE control_settings SET collection_enabled = ? WHERE id = 1",
            (command == "resume",),
        )
    return _status(db, owner)


def local_command(db: sqlite3.Connection, command: Command) -> Status:
    with transaction(db):
        return _apply(db, command)


def next_offset(db: sqlite3.Connection, bot_id: int) -> int:
    # Telegram хранит события сутки. После долгого простоя номера могут начаться заново.
    row = db.execute(
        """SELECT update_id, received_at > unixepoch() - 86400
           FROM bot_updates WHERE bot_id = ? ORDER BY id DESC LIMIT 1""",
        (bot_id,),
    ).fetchone()
    return int(row[0]) + 1 if row and row[1] else 0


def _record(db: sqlite3.Connection, bot_id: int, update_id: int, command: str | None) -> int | None:
    saved = db.execute(
        """INSERT INTO bot_updates(bot_id, update_id, command) VALUES (?, ?, ?)
           ON CONFLICT(bot_id, update_id) DO NOTHING""",
        (bot_id, update_id, command),
    )
    return saved.lastrowid if saved.rowcount else None


def process_update(
    db: sqlite3.Connection,
    bot_id: int,
    update_id: int,
    command: Command | None,
    *,
    owner: int | None = None,
) -> Status | None:
    with transaction(db):
        added = _record(db, bot_id, update_id, command)
        if not added or command is None or command == "pair":
            return None
        return _apply(db, command, owner)


def review(outbox: Outbox, request: Review, command: str) -> str:
    if request.action == "list":
        return review_text(outbox.to_review(request.after), command)
    if request.action == "help":
        return f"Запроси {command} и скопируй команду для нужной попытки."
    if not outbox.resolve(request.key, request.action):
        return f"Попытка уже сверена или ключ не подходит. Проверь {command}."
    if request.action == "sent":
        return "Получение подтверждено вручную. Карточку повторно не отправляем."
    return "Повтор разрешён. Карточка в очереди до запуска отправителя."


def process_review(
    db: sqlite3.Connection, bot_id: int, update_id: int, owner: int, request: Review
) -> str | None:
    with transaction(db):
        if not _record(db, bot_id, update_id, "review"):
            return None
        text = review(Outbox(db, owner), request, "/review")
        return f"{text}\n\n{REVIEW_HINT}" if request.action in ("list", "help") else text


def process_request(
    db: sqlite3.Connection, bot_id: int, update_id: int, owner: int, request: Request
) -> Answer | None:
    with transaction(db):
        command = "example" if request.action == "example" else "review"
        if not _record(db, bot_id, update_id, command):
            return None
        if request.action == "reels":
            # Новый запрос завершает прошлый проход, в том числе при пустой очереди.
            db.execute(
                "DELETE FROM active_reviews WHERE bot_id=? AND recipient_id=?", (bot_id, owner)
            )
        return Feedback(db, owner).request(request)


def process_choice(
    db: sqlite3.Connection,
    bot_id: int,
    update_id: int,
    owner: int,
    message_id: int,
    choice: Choice | None,
) -> Answer | None:
    with transaction(db):
        recorded = _record(db, bot_id, update_id, "feedback")
        if not recorded:
            return None
        return Feedback(db, owner).choose(bot_id, message_id, recorded, choice)


def process_reason(
    db: sqlite3.Connection, bot_id: int, update_id: int, owner: int, prompt_id: int, text: str
) -> tuple[int, Answer] | None:
    """Версия оценки, причина и позиция опроса должны согласоваться даже после сбоя."""
    with transaction(db):
        feedback = Feedback(db, owner)
        row = feedback.prompt(bot_id, prompt_id)
        if not row:
            return None
        recorded = _record(db, bot_id, update_id, "feedback")
        if not recorded:
            return None
        return row["message_id"], feedback.explain(row, recorded, text)
