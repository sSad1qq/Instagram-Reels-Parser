"""Снимок SQLite и сверка состояния до первого запуска восстановленной базы."""

import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from reels.adapters.instagram.fields import reel_url
from reels.adapters.sqlite.collector import verify_captures
from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.database import (
    open_database,
    read_database,
    transaction,
)
from reels.adapters.sqlite.feedback import LOCAL_FEEDBACK_SOURCE
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.runtime import next_session


def snapshot(source: Path, target: Path, trial: str | None) -> None:
    """Старую схему обновляем только в отдельном файле. Учитываем и страницы WAL."""
    target.touch(mode=0o600, exist_ok=False)
    with (
        read_database(source, allow_older=True) as db,
        closing(sqlite3.connect(target, autocommit=True)) as copy,
    ):
        db.execute("BEGIN")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        created = datetime.now(UTC).isoformat()
        db.backup(copy)
        copy.execute("PRAGMA journal_mode = DELETE")
    with open_database(target) as copy:
        copy.execute(
            "INSERT INTO recovery_hold(id, created_at, source_schema, trial) VALUES (1, ?, ?, ?)",
            (created, version, trial),
        )


def _check_deliveries(db: sqlite3.Connection) -> None:
    # Внешние ключи не гарантируют, что карточка относится к своему показу,
    # а её состояние согласовано с последней попыткой. Особенно опасен ложный pending.
    mismatch = db.execute(
        """SELECT d.id FROM deliveries d JOIN shows s ON s.id = d.show_id
           LEFT JOIN delivery_attempts a ON a.delivery_id = d.id AND a.number = d.attempts
           WHERE s.reel_code IS NOT d.reel_code
              OR d.attempts != (SELECT count(*) FROM delivery_attempts WHERE delivery_id = d.id)
              OR (d.attempts > 0 AND a.number IS NULL)
              OR EXISTS (SELECT 1 FROM delivery_attempts p WHERE p.delivery_id = d.id
                         AND (p.number > d.attempts OR (p.number < d.attempts
                         AND p.outcome IS NOT 'rate_limited' AND p.decision IS NOT 'retry')))
              OR d.state != CASE
                  WHEN d.attempts = 0 THEN 'pending'
                  WHEN a.outcome IS NULL THEN 'sending'
                  WHEN a.decision = 'retry' OR a.outcome = 'rate_limited' THEN 'pending'
                  WHEN a.decision = 'sent' OR a.outcome = 'sent' THEN 'sent'
                  WHEN a.outcome = 'rejected' THEN 'failed'
                  ELSE 'unknown' END
           LIMIT 1"""
    ).fetchone()
    if mismatch:
        raise ValueError(f"Карточка {mismatch[0]} не согласована с показом или журналом попыток")


def summary(db: sqlite3.Connection, folder: Path) -> dict[str, object]:
    """Только счётчики и позиции. Содержимое карточек, реплик и оценок не выводим."""
    _check_deliveries(db)
    media = verify_captures(db, folder)
    tables = (
        "shows",
        "publications",
        "feedback_events",
        "preference_versions",
        "preference_decisions",
        "transcripts",
        "judgments",
        "digests",
        "digest_items",
        "bot_updates",
        "delivery_attempts",
        "runtime_sessions",
        "runtime_calls",
        "judge_calls",
    )
    pending = next_session(db)
    # Смещение определяется порядком фиксации, а не наибольшим номером Telegram.
    positions = db.execute(
        """SELECT update_id FROM bot_updates WHERE id IN
           (SELECT max(id) FROM bot_updates WHERE bot_id != ? GROUP BY bot_id) ORDER BY bot_id""",
        (LOCAL_FEEDBACK_SOURCE,),
    )
    return {
        **media,
        "rows": {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in tables},
        "jobs": dict(db.execute("SELECT state, count(*) FROM jobs GROUP BY state")),
        "deliveries": dict(db.execute("SELECT state, count(*) FROM deliveries GROUP BY state")),
        "last_updates": [r[0] for r in positions],
        "pauses": {
            "manual": not collection_enabled(db),
            "source": bool(db.execute("SELECT 1 FROM collector_pause").fetchone()),
            "jobs": dict(db.execute("SELECT stage, reason FROM job_pauses")),
        },
        "slots": dict(db.execute("SELECT kind, slot FROM runtime_schedule")),
        "remaining": pending[2] - pending[3] if pending else 0,
        "reserved_without_result": db.execute(
            """SELECT count(*) FROM runtime_calls r LEFT JOIN judge_calls j USING(job_id,claim_no)
               WHERE j.job_id IS NULL"""
        ).fetchone()[0],
    }


def archive_info(db: sqlite3.Connection, folder: Path) -> dict[str, object]:
    row = db.execute("SELECT * FROM recovery_hold WHERE id=1 AND restore_id IS NULL").fetchone()
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if not row or not 1 <= row["source_schema"] <= version:
        raise ValueError("Ожидалась закрытая резервная копия")
    return {
        "schema_version": version,
        "source_schema": row["source_schema"],
        "trial": row["trial"],
        "created_at": row["created_at"],
        **summary(db, folder),
    }


def restore_state(path: Path) -> dict[str, object]:
    """Обрабатываем только копию в новом каталоге, до её публикации."""
    with open_database(path, recovery=True) as db, transaction(db):
        restore_id = uuid4().hex
        changed = db.execute(
            "UPDATE recovery_hold SET restore_id=? WHERE id=1 AND restore_id IS NULL", (restore_id,)
        )
        if changed.rowcount != 1:
            raise ValueError("Не найдена блокировка резервной копии")
        owners = db.execute(
            "SELECT DISTINCT recipient_id FROM deliveries WHERE state='sending'"
        ).fetchall()
        interrupted = sum(Outbox(db, row[0]).recover() for row in owners)
        expired = JobQueue(db).recover_expired()
        return {"restore_id": restore_id, "interrupted": interrupted, "expired": expired}


def status(path: Path, trial: str | None, *, review: bool = False) -> dict[str, object]:
    with read_database(path) as db:
        db.execute("BEGIN")
        hold = db.execute("SELECT * FROM recovery_hold").fetchone()
        result = summary(db, path.parent / "artifacts")
        result["blocked"] = hold is not None
        if hold:
            if hold["trial"] != trial or not hold["restore_id"]:
                raise ValueError("Проверьте каталог восстановления и режим --trial")
            result.update(restore_id=hold["restore_id"], created_at=hold["created_at"])
        if review:
            rows = db.execute(
                """SELECT id, state, reel_code, recipient_id, message_id, confirmed_by_owner,
                          attempts FROM deliveries ORDER BY id"""
            )
            result["cards"] = [
                {
                    "id": card["id"],
                    "state": card["state"],
                    "url": reel_url(card["reel_code"]),
                    "recipient_id": card["recipient_id"],
                    "message_id": card["message_id"],
                    "confirmed_by_owner": bool(card["confirmed_by_owner"]),
                    "attempts": card["attempts"],
                }
                for card in rows
            ]
        return result


def confirm(path: Path, trial: str | None, restore_id: str, pending: list[int]) -> None:
    """Явное решение владельца для одного восстановления, без сетевых действий."""
    with read_database(path) as db:
        verify_captures(db, path.parent / "artifacts")
    with open_database(path, recovery=True) as db, transaction(db):
        row = db.execute("SELECT trial,restore_id FROM recovery_hold WHERE id=1").fetchone()
        if not row or not restore_id or tuple(row) != (trial, restore_id):
            raise ValueError("Нужен идентификатор именно этого восстановления")
        _check_deliveries(db)
        ready = db.execute("SELECT id FROM deliveries WHERE state='pending' ORDER BY id")
        if sorted(pending) != [r[0] for r in ready]:
            raise ValueError("Сверьте каждую pending с чатом и перечислите номера через --pending")
        if db.execute("SELECT 1 FROM deliveries WHERE state='sending'").fetchone():
            raise ValueError("Остались прерванные попытки. Проверьте копию")
        # unknown и failed по-прежнему требуют отдельного решения через sender review.
        db.execute("DELETE FROM recovery_hold")
