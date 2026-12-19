"""Один проход таймера. Браузер, Codex и Telegram здесь не запускаются."""

import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from reels.adapters.sqlite.cleanup import cleanup
from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.digest import daily_digest, saved_digest
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.preferences import current_version
from reels.adapters.sqlite.runtime import (
    calls,
    event,
    next_session,
    recent,
    schedule,
    waiting_for_judge,
)
from reels.runtime.config import WORKERS, Config, Location, Permissions
from reels.runtime.locks import lock_active, process_lock


class Busy(Exception):
    """Этап занят другим процессом. Отложим его до следующего прохода."""


def activity(data: Path) -> dict[str, bool]:
    return {name: lock_active(data / f"runtime-{name}.lock") for name in ("run", *WORKERS)}


def _digest(db: sqlite3.Connection, location: Location, config: Config, day: date, run: str) -> str:
    try:
        owner = location.binding().owner
    except ValueError:
        return "binding_required"
    if saved_digest(db, owner, day):
        return "already_saved"
    if current_version(db, owner) is None:
        return "waiting_preferences"
    try:
        report = daily_digest(
            db,
            owner,
            day,
            limit=config.digest_limit,
            model=config.model,
            trial=location.trial,
            save=True,
        )
    except ValueError:
        # Изменившиеся входы нельзя записать даже за прошедший интервал.
        return "retry"
    items = report["items"]
    assert isinstance(items, list)
    event(db, run, "digest", "saved", cards=len(items), day=int(day.strftime("%Y%m%d")))
    return "saved"


def _cleanup(db: sqlite3.Connection, location: Location, run: str) -> str:
    data = location.data
    try:
        owner = location.binding().owner
    except ValueError:
        return "binding_required"
    try:
        with (
            process_lock(data / "media.lock", Busy()),
            process_lock(data / "collector.active", Busy()),
        ):
            version = current_version(db, owner)
            if version is None:
                return "waiting_preferences"
            result = cleanup(
                JobQueue(db), data / "artifacts", 10, apply=True, selection=(owner, version)
            )
    except Busy:
        return "busy"
    if result["eligible"]:
        event(db, run, "cleanup", "processed", **result)
    return "failed" if result["failed"] else "checked"


def tick(
    location: Location,
    config: Config,
    permissions: Permissions,
    run: str,
    *,
    now: datetime | None = None,
) -> dict[str, object]:
    instant = now or datetime.now(UTC)
    if instant.tzinfo is None:
        raise ValueError("Укажите момент времени с часовым поясом")
    local = instant.astimezone(config.zone)
    active = activity(location.data)
    with open_database(location.database) as db:
        expired = JobQueue(db).recover_expired()
        if expired:
            event(db, run, "tick", "recovered", jobs=expired)
        session = schedule(
            db,
            "collector",
            local,
            config.collect_at if config.collection_enabled else (),
            config.session_size,
        )
        # Подборка из мастера не должна резервировать карточки у автоотправки.
        digest_at = "" if permissions.auto_dialogues else config.digest_at
        slot = schedule(db, "digest", local, (digest_at,) if digest_at else ())
        digest_state = "waiting" if digest_at else "disabled"
        if slot:
            digest_state = _digest(db, location, config, date.fromisoformat(slot[:10]), run)
            if digest_state not in ("saved", "already_saved"):
                event(db, run, "digest", digest_state)
        cleanup_state = "disabled"
        if config.cleanup_enabled and permissions.apply_cleanup:
            cleanup_state = _cleanup(db, location, run)
            if cleanup_state not in ("checked", "busy", "failed"):
                event(db, run, "cleanup", cleanup_state)
        missing = [
            k for k, enabled in config.enabled(permissions).items() if enabled and not active[k]
        ]
        event(db, run, "tick", "missing_" + "_".join(missing) if missing else "ok")
    return {
        "local_time": local.isoformat(timespec="seconds"),
        "expired": expired,
        "session": session,
        "digest_slot": slot,
        "digest": digest_state,
        "cleanup": cleanup_state,
        "enabled": config.enabled(permissions),
        "active": active,
    }


def status(location: Location, config: Config) -> dict[str, object]:
    today = datetime.now(config.zone).date()
    with read_database(location.database) as db:
        db.execute("BEGIN")
        source = db.execute("SELECT reason FROM collector_pause WHERE id=1").fetchone()
        total, accepted, unique, last = db.execute(
            "SELECT count(*), count(reel_code), count(DISTINCT reel_code), max(observed_at)"
            " FROM shows"
        ).fetchone()
        jobs = dict(db.execute("SELECT state, count(*) FROM jobs GROUP BY state"))
        media_bytes = db.execute(
            """SELECT coalesce(sum(a.size),0) FROM artifacts a
               LEFT JOIN media_features f USING(capture_id)
               WHERE f.files_state IS NULL OR f.files_state != 'deleted'"""
        ).fetchone()[0]
        pending = next_session(db)
        auto = lock_active(location.data / "auto-dialogues.lock")
        waiting = waiting_for_judge(db, feed_owner=location.binding().owner if auto else None)
        return {
            "active": activity(location.data),
            "adaptive_feed": lock_active(location.data / "adaptive-feed.lock"),
            "apply_interests": lock_active(location.data / "apply-interests.lock"),
            "reject_mismatches": lock_active(location.data / "reject-mismatches.lock"),
            "auto_dialogues": auto,
            "configured": config.enabled(Permissions(True, True, True, True)),
            "timezone": config.timezone,
            "collect_at": config.collect_at,
            "digest_at": "" if auto else config.digest_at,
            "slots": dict(db.execute("SELECT kind, slot FROM runtime_schedule")),
            "remaining": pending[2] - pending[3] if pending else 0,
            "manual_pause": not collection_enabled(db),
            "source_pause": _source_state(source[0]) if source else None,
            "judge_pause": JobQueue(db).pause_reason("judge"),
            "pressure": [row[0] for row in db.execute("SELECT resource FROM runtime_pressure")],
            "jobs": jobs,
            "backlog": jobs.get("running", 0) + jobs.get("pending", 0) + waiting,
            "queue_limit": config.queue_limit,
            "media_bytes": media_bytes,
            "media_limit": config.media_bytes,
            "shows": total,
            "unique": unique,
            "repeats": accepted - unique,
            "skipped": total - accepted,
            "last_show": last,
            "without_metrics": db.execute(
                """SELECT count(*) FROM shows s WHERE reel_code IS NOT NULL AND NOT EXISTS
                   (SELECT 1 FROM measurements m WHERE m.show_id=s.id)"""
            ).fetchone()[0],
            "waiting_for_judge": waiting,
            "candidates": db.execute("SELECT count(*) FROM judge_candidates").fetchone()[0],
            "calls_today": calls(db, today),
            "daily_limit": min(config.daily_calls, 3) if auto else config.daily_calls,
            "judge_calls": dict(
                db.execute("SELECT outcome,count(*) FROM judge_calls GROUP BY outcome")
            ),
            "deliveries": dict(db.execute("SELECT state,count(*) FROM deliveries GROUP BY state")),
            "events": recent(db),
        }


def _source_state(reason: str) -> str:
    if "вход" in reason.lower():
        return "login_required"
    return "feed_stalled" if reason == "Лента не меняется" else "source_stopped"
