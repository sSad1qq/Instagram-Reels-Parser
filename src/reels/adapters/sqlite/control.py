"""Входящие события и флаг сбора фиксируются одной короткой транзакцией."""

import sqlite3
from datetime import UTC, datetime

from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.outbox import Outbox
from reels.application.control import Command, Status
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
        deliveries=dict(
            db.execute(
                """SELECT state, count(*) FROM deliveries
                   WHERE ? IS NULL OR recipient_id = ? GROUP BY state""",
                (owner, owner),
            )
        ),
    )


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


def _record(db: sqlite3.Connection, bot_id: int, update_id: int, command: str | None) -> bool:
    return (
        db.execute(
            """INSERT INTO bot_updates(bot_id, update_id, command) VALUES (?, ?, ?)
           ON CONFLICT(bot_id, update_id) DO NOTHING""",
            (bot_id, update_id, command),
        ).rowcount
        == 1
    )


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
        return review(Outbox(db, owner), request, "/review")
