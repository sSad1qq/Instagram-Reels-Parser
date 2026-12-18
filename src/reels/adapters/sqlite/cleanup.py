"""Явная очистка только подготовленных материалов с истёкшим сроком хранения."""

from pathlib import Path

from reels.adapters.artifacts import cleanup_files
from reels.adapters.sqlite.collector import manifest
from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.jobs import JobQueue
from reels.application.jobs import JobSpec, Lease, LeaseLost

# Любой ещё не завершённый потребитель того же Reel сохраняет комплект целиком.
_ELIGIBLE = """SELECT c.id, c.reel_code FROM captures c
    JOIN media_features f ON f.capture_id = c.id
    WHERE f.files_state != 'deleted'
      AND julianday(c.keep_until) <= julianday(? / 1000.0, 'unixepoch')
      AND NOT EXISTS (
          SELECT 1 FROM judge_candidates a WHERE a.capture_id = c.id
              AND NOT EXISTS (SELECT 1 FROM judgments r WHERE r.version_id = a.version_id
                              AND r.capture_id = a.capture_id))
      AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.reel_code = c.reel_code
                      AND j.stage != 'cleanup' AND j.state != 'done')"""


def _remove(queue: JobQueue, folder: Path, lease: Lease) -> str:
    key = lease.spec.inputs["capture"]
    db = queue.db
    row, items = manifest(db, key)
    if row["reel_code"] != lease.spec.reel_code:
        raise ValueError("Задание не соответствует захвату")
    # Хеширование выполняется без блокировки SQLite.
    group, paths = cleanup_files(folder, key, items, resuming=row["files_state"] == "deleting")
    with transaction(db):
        if not db.execute(_ELIGIBLE + " AND c.id = ?", (queue.clock_ms(), key)).fetchone():
            queue.release(lease)
            return "busy"
        queue.renew(lease, lease_seconds=60)
        # Фиксируем намерение ДО первого unlink. После сбоя можно продолжить с остатка.
        db.execute(
            "UPDATE media_features SET files_state = 'deleting' WHERE capture_id = ?", (key,)
        )

    with transaction(db):
        if not db.execute(_ELIGIBLE + " AND c.id = ?", (queue.clock_ms(), key)).fetchone():
            queue.release(lease)
            return "busy"
        # Проверка выдачи и до семи удалений под одной короткой блокировкой записи.
        queue.complete(lease, key)
        for path in paths:
            path.unlink()
        if group.exists():
            group.rmdir()
        db.execute("UPDATE media_features SET files_state = 'deleted' WHERE capture_id = ?", (key,))
    return "deleted"


def cleanup(
    queue: JobQueue,
    folder: Path,
    limit: int,
    *,
    apply: bool,
    selection: tuple[int, int] | None = None,
) -> dict[str, int]:
    # Задача на ручной проверке или с отложенным повтором не должна занимать всю партию.
    now = queue.clock_ms()
    # Таймер не должен опередить отбор, если обработчик остановился после подготовки.
    selected = ""
    params: tuple[int, ...] = ()
    if selection is not None:
        owner, version = selection
        selected = """ AND (EXISTS (SELECT 1 FROM preference_decisions p
                             WHERE p.capture_id=c.id AND p.version_id=?)
                        OR EXISTS (SELECT 1 FROM feedback_items i
                             WHERE i.recipient_id=? AND i.reel_code=c.reel_code)
                        OR EXISTS (SELECT 1 FROM deliveries d
                             WHERE d.recipient_id=? AND d.reel_code=c.reel_code))"""
        params = (version, owner, owner)
    candidates = queue.db.execute(
        _ELIGIBLE
        + selected
        + """ AND NOT EXISTS (
                 SELECT 1 FROM jobs k WHERE k.reel_code = c.reel_code AND k.stage = 'cleanup'
                   AND (k.state IN ('review', 'needs_capture', 'done')
                        OR k.available_at_ms > ? OR k.lease_until_ms > ?))
              ORDER BY f.files_state, c.keep_until, c.id LIMIT ?""",
        (now, *params, now, now, limit),
    ).fetchall()
    counts = {"eligible": len(candidates), "deleted": 0, "busy": 0, "failed": 0}
    if not apply:
        return counts
    for key, code in candidates:
        job = queue.enqueue(JobSpec("cleanup", code, {"capture": key}))
        lease = queue.claim("cleanup", job_id=job.id, lease_seconds=60)
        if lease is None:
            counts["busy"] += 1
            continue
        try:
            try:
                status = _remove(queue, folder, lease)
            except (OSError, ValueError):
                queue.fail(lease, "Не удалось безопасно удалить комплект файлов")
                status = "failed"
            counts[status] += 1
        except LeaseLost:
            counts["busy"] += 1
    return counts
