"""Однократная проверка меню после завершения автоматической оценки ленты."""

import sqlite3

from reels.adapters.sqlite.feed import available_feed_shows
from reels.adapters.sqlite.judge import Stale, checked_verdict, load_candidate
from reels.adapters.sqlite.preferences import current_version
from reels.application.judge import InvalidAnswer
from reels.domain.preferences import INNUENDO_RULE_VERSION


def next_miss(db: sqlite3.Connection, run: str, model: str) -> tuple[int, str] | None:
    # Только свежие результаты этого запуска. Храним в журнале номер задания,
    # без имени автора, адреса или кода публикации.
    row = db.execute(
        """SELECT j.id, j.reel_code FROM runtime_events e
           JOIN jobs j ON j.id=json_extract(e.counters, '$.miss_job')
           WHERE e.run_id=? AND e.component='judge' AND e.event='result'
             AND e.created_at BETWEEN unixepoch()-900 AND unixepoch()
             AND json_extract(j.inputs, '$.model')=?
             AND NOT EXISTS (
                 SELECT 1 FROM runtime_events seen WHERE seen.run_id=e.run_id
                   AND seen.component='collector' AND seen.event='check_miss'
                   AND json_extract(seen.counters, '$.job')=j.id)
           ORDER BY e.id LIMIT 1""",
        (run, model),
    ).fetchone()
    return (row[0], row[1]) if row else None


def confirmed_miss(db: sqlite3.Connection, owner: int, code: str) -> bool:
    """Повторно сверяем актуальность, источник, вызов Codex, кадры и цитаты."""
    version = current_version(db, owner)
    if version is None:
        return False
    rows = db.execute(
        """SELECT r.job_id, r.decision, c.show_id, json_extract(j.inputs, '$.model')
           FROM judgments r JOIN jobs j ON j.id=r.job_id
           JOIN runtime_calls q ON q.job_id=j.id AND q.claim_no=j.claim_no
           JOIN captures c ON c.id=r.capture_id AND c.reel_code=j.reel_code
           JOIN preference_versions v ON v.id=r.version_id
           WHERE v.recipient_id=? AND v.id=? AND v.rules=? AND j.reel_code=?
             AND r.created_at BETWEEN unixepoch()-900 AND unixepoch()""",
        (owner, version, INNUENDO_RULE_VERSION, code),
    ).fetchall()
    if len(rows) != 1:
        return False
    job, decision, show, model = rows[0]
    if decision != "мимо" or show not in available_feed_shows(db, owner):
        return False
    try:
        spec, candidate = load_candidate(db, owner, version, show, model)
        checked, _ = checked_verdict(db, spec, candidate, version, "мимо")
        return job == checked and candidate.require_innuendo and spec.reel_code == code
    except (Stale, InvalidAnswer, ValueError, RecursionError):
        return False
