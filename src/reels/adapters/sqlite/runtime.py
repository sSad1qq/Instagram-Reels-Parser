"""Журнал локального запуска, расписание и ограничения общих ресурсов."""

import json
import sqlite3
from datetime import date, datetime, timedelta
from uuid import uuid4

from reels.adapters.sqlite.database import transaction
from reels.application.collector import Limits
from reels.application.jobs import Lease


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


def schedule(
    db: sqlite3.Connection, kind: str, local: datetime, times: tuple[str, ...], size: int = 1
) -> str | None:
    """Только последний наступивший интервал. После долгого сна не запускаем серию партий."""
    if local.tzinfo is None:
        raise ValueError("Для расписания нужен часовой пояс")
    with transaction(db):
        if not times:
            db.execute("DELETE FROM runtime_schedule WHERE kind=?", (kind,))
            return None
        today = local.date()
        key = str(local.tzinfo) + " " + " ".join(sorted(times))
        db.execute(
            """INSERT INTO runtime_schedule(kind,schedule,since) VALUES (?,?,?)
               ON CONFLICT(kind) DO UPDATE SET schedule=excluded.schedule,
                   since=excluded.since, slot=NULL
               WHERE schedule != excluded.schedule""",
            (kind, key, today.isoformat()),
        )
        since, previous = db.execute(
            "SELECT since, slot FROM runtime_schedule WHERE kind=?", (kind,)
        ).fetchone()
        due = [t for t in times if t <= local.strftime("%H:%M")]
        day = today if due else today - timedelta(days=1)
        if day.isoformat() < since:
            return None
        slot = f"{day.isoformat()}T{max(due or times)}"
        if previous and slot <= previous:
            return previous if slot == previous else None
        db.execute("UPDATE runtime_schedule SET slot=? WHERE kind=?", (slot, kind))
        if kind == "collector":
            db.execute(
                """INSERT INTO runtime_sessions(slot,session_id,size) VALUES (?,?,?)
                   ON CONFLICT(slot) DO NOTHING""",
                (slot, uuid4().hex, size),
            )
        return slot


def next_session(db: sqlite3.Connection) -> tuple[str, str, int, int] | None:
    """Не переходим к более старому сеансу после завершения нового."""
    row = db.execute(
        """SELECT s.slot, s.session_id, s.size,
                  (SELECT count(*) FROM shows WHERE session_id = s.session_id) AS progress
           FROM runtime_sessions s JOIN runtime_schedule a ON a.slot=s.slot
           WHERE a.kind='collector'"""
    ).fetchone()
    if not row or row["progress"] >= row["size"]:
        return None
    return row["slot"], row["session_id"], row["size"], row["progress"]


def waiting_for_judge(db: sqlite3.Connection) -> int:
    # При выключенном judge задание ещё не создано, но кандидат уже занимает место.
    row = db.execute(
        """SELECT count(*) FROM judge_candidates c
           WHERE NOT EXISTS (SELECT 1 FROM judgments r WHERE r.capture_id=c.capture_id
                              AND r.version_id=c.version_id)
             AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.stage='judge'
                              AND j.reel_code=c.reel_code AND j.state IN ('pending','running')
                              AND json_extract(j.inputs,'$.preferences')
                                  = CAST(c.version_id AS TEXT))"""
    ).fetchone()
    return int(row[0])


def take_source_notice(db: sqlite3.Connection) -> str | None:
    with transaction(db):
        row = db.execute("SELECT reason FROM collector_pause WHERE id=1").fetchone()
        if row and db.execute("INSERT OR IGNORE INTO runtime_source_notice VALUES (1)").rowcount:
            return str(row[0])
    return None


def pressure(
    db: sqlite3.Connection,
    limits: Limits,
    resume_percent: int,
    queue: int,
    used: int,
    *,
    required: int = 0,
) -> str | None:
    """Проверяем оба ресурса. Паузы владельца и источника живут независимо."""
    with transaction(db):
        if used + required > limits.media_bytes and required:
            # Не открывать браузер каждый раз заново, пока для записи нет места.
            db.execute(
                """INSERT INTO runtime_pressure(resource,required) VALUES ('files',?)
                   ON CONFLICT(resource) DO UPDATE SET required=excluded.required""",
                (required,),
            )
        for resource, value, cap in (
            ("queue", queue, limits.queue),
            ("files", used, limits.media_bytes),
        ):
            if value >= cap:
                db.execute(
                    "INSERT OR IGNORE INTO runtime_pressure(resource) VALUES (?)", (resource,)
                )
            elif value * 100 <= cap * resume_percent:
                db.execute(
                    "DELETE FROM runtime_pressure WHERE resource=? AND required<=?",
                    (resource, cap - value),
                )
        row = db.execute(
            "SELECT resource FROM runtime_pressure ORDER BY resource LIMIT 1"
        ).fetchone()
        return row[0] if row else None


def calls(db: sqlite3.Connection, day: date) -> int:
    row = db.execute("SELECT count(*) FROM runtime_calls WHERE day=?", (day.isoformat(),))
    return int(row.fetchone()[0])


def reserve(db: sqlite3.Connection, day: date, limit: int, lease: Lease) -> bool:
    with transaction(db):
        if calls(db, day) >= limit:
            return False
        return (
            db.execute(
                """INSERT INTO runtime_calls(job_id,claim_no,day) VALUES (?,?,?)
               ON CONFLICT(job_id,claim_no) DO NOTHING""",
                (lease.job_id, lease.number, day.isoformat()),
            ).rowcount
            == 1
        )
