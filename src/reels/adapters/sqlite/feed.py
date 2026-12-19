"""Настройка просмотра по текущим голосам. Личные данные не попадают в журнал."""

import sqlite3
from collections import Counter

# В журнале максимум 1000 событий всех процессов. Для прежних сеансов не
# восстанавливаем решения по косвенным признакам. Учитываем исправления оценок.
_HISTORY = """
    SELECT e.event, s.id AS show_id, s.reel_code IS NOT NULL AS captured,
           f.id IS NULL AND m.files_state='ready' AND NOT EXISTS (
               SELECT 1 FROM deliveries d WHERE d.recipient_id=v.recipient_id
               AND d.reel_code=s.reel_code
           ) AS available,
           json_extract(e.counters, '$.tail_end') AS ended,
           json_extract(e.counters, '$.elapsed_ms') AS elapsed_ms,
           CASE WHEN z.item_id IS NULL THEN f.content_signal END AS vote
    FROM runtime_events e
    JOIN preference_versions v ON v.id = json_extract(e.counters, '$.rule_id')
    JOIN shows s ON s.session_id=e.run_id AND s.position=json_extract(e.counters, '$.position')
    LEFT JOIN captures c ON c.show_id=s.id AND c.reel_code=s.reel_code
    LEFT JOIN media_features m ON m.capture_id=c.id
    LEFT JOIN current_feedback f ON f.recipient_id=v.recipient_id AND f.reel_code=s.reel_code
    LEFT JOIN preference_exclusions z ON z.item_id=f.id
    WHERE e.component='feed' AND v.recipient_id=?
    ORDER BY e.id DESC
"""


def _skips(rows: list[sqlite3.Row]) -> int:
    skipped = 0
    for row in rows:
        if row["event"] == "explore":
            break
        if row["event"] == "skip":
            skipped += 1
    return skipped


def _cautious(rows: list[sqlite3.Row]) -> bool:
    votes = [row["vote"] for row in rows if row["event"] == "match" and row["vote"]][:10]
    return len(votes) >= 4 and sum(votes) < 0


def feed_state(db: sqlite3.Connection, owner: int) -> tuple[int, bool]:
    rows = db.execute(_HISTORY, (owner,)).fetchall()
    return _skips(rows), _cautious(rows)


def available_feed_shows(db: sqlite3.Connection, owner: int) -> list[int]:
    """Общая выборка для ручного просмотра и проверки перед автоотправкой."""
    return [int(r["show_id"]) for r in db.execute(_HISTORY, (owner,)) if r["available"]]


def unchecked_feed_shows(db: sqlite3.Connection, owner: int) -> set[int]:
    """После очередной оценки не тратим лимит на пересмотр уже разобранных сцен."""
    available = set(available_feed_shows(db, owner))
    if not available:
        return set()
    checked = db.execute(
        """SELECT c.show_id FROM judgments r
           JOIN captures c ON c.id=r.capture_id
           JOIN preference_versions v ON v.id=r.version_id
           WHERE v.recipient_id=?""",
        (owner,),
    )
    return available.difference(row[0] for row in checked)


def next_feed_show(db: sqlite3.Connection, owner: int) -> int | None:
    """Самая свежая подготовленная запись без оценки, карточки и отправки."""
    return next(iter(available_feed_shows(db, owner)), None)


def feed_status(db: sqlite3.Connection, owner: int, limit: int) -> dict[str, object]:
    rows = db.execute(_HISTORY, (owner,)).fetchall()
    window = rows[:limit]
    return {
        "shows": len(window),
        "actions": dict(Counter(r["event"] for r in window)),
        "available": sum(bool(r["available"]) for r in rows),
        "captured": sum(r["captured"] for r in window),
        "end_observed": sum(bool(r["ended"]) for r in window),
        "elapsed_ms": sum(r["elapsed_ms"] for r in window),
        "positive": sum(r["vote"] == 1 for r in window),
        "negative": sum(r["vote"] == -1 for r in window),
        "cautious": _cautious(rows),
        "skips_since_exploration": _skips(rows),
    }
