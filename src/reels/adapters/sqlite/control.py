"""Входящие события и флаг сбора фиксируются одной короткой транзакцией."""

import sqlite3
from datetime import UTC, datetime

from reels.adapters.sqlite.database import transaction
from reels.application.control import Command, Status


def collection_enabled(db: sqlite3.Connection) -> bool:
    row = db.execute("SELECT collection_enabled FROM control_settings WHERE id = 1").fetchone()
    if not row:
        raise ValueError("Отсутствуют настройки сбора")
    return bool(row[0])


def _status(db: sqlite3.Connection) -> Status:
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
    )


def _apply(db: sqlite3.Connection, command: Command) -> Status:
    if command in ("pause", "resume"):
        db.execute(
            "UPDATE control_settings SET collection_enabled = ? WHERE id = 1",
            (command == "resume",),
        )
    return _status(db)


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


def process_update(
    db: sqlite3.Connection, bot_id: int, update_id: int, command: Command | None
) -> Status | None:
    with transaction(db):
        added = db.execute(
            """INSERT INTO bot_updates(bot_id, update_id, command) VALUES (?, ?, ?)
               ON CONFLICT(bot_id, update_id) DO NOTHING""",
            (bot_id, update_id, command),
        ).rowcount
        if not added or command is None or command == "pair":
            return None
        return _apply(db, command)
