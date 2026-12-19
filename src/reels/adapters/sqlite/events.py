"""Ограниченный журнал процессов. Сохраняем коды и числовые счётчики."""

import json
import sqlite3

from reels.adapters.sqlite.database import transaction


def event(db: sqlite3.Connection, run: str, component: str, code: str, **counters: int) -> None:
    """События с данными от внешних сервисов сюда не передаются."""
    with transaction(db):
        last = db.execute(
            "SELECT run_id, event FROM runtime_events WHERE component=? ORDER BY id DESC LIMIT 1",
            (component,),
        ).fetchone()
        if not counters and last and tuple(last) == (run, code):
            return
        db.execute(
            "INSERT INTO runtime_events(run_id,component,event,counters) VALUES (?,?,?,?)",
            (run, component, code, json.dumps(counters, ensure_ascii=False)),
        )
        db.execute("DELETE FROM runtime_events WHERE id <= last_insert_rowid() - 1000")


def recent(db: sqlite3.Connection, limit: int = 20) -> list[dict[str, object]]:
    rows = db.execute(
        """SELECT datetime(created_at,'unixepoch') || 'Z' AS utc, run_id, component,
                  event, counters FROM runtime_events ORDER BY id DESC LIMIT ?""",
        (limit,),
    )
    return [{**dict(row), "counters": json.loads(row["counters"])} for row in rows]
