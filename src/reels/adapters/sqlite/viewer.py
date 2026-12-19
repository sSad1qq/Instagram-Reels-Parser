"""Данные каталога. Один Reel независимо от числа показов, авторов и замеров."""

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path

from reels.adapters.artifacts import locate_file
from reels.adapters.sqlite.collector import manifest
from reels.application.collector import Artifact
from reels.application.feedback import REASONS
from reels.domain.statistics import instant


@dataclass
class Reel:
    code: str
    collected: str
    shows: int
    authors: list[str] = field(default_factory=list)
    caption: str | None = None
    published: str | None = None
    metrics: dict[str, dict[str, object]] = field(default_factory=dict)
    rating: str | None = None
    reason: str | None = None
    note: str | None = None
    video: bool = False
    audio: bool = False
    poster: int | None = None
    speech: str | None = None
    decision: str | None = None


def recipient(db: sqlite3.Connection, selected: int | None) -> int | None:
    owners = {
        r[0]
        for r in db.execute(
            "SELECT recipient_id FROM feedback_items "
            "UNION SELECT recipient_id FROM preference_versions"
        )
    }
    if selected is not None:
        if selected not in owners:
            raise ValueError("Для этого получателя нет оценок или настроек отбора")
        return selected
    if len(owners) > 1:
        raise ValueError("В базе несколько получателей. Выберите одного через --recipient")
    return next(iter(owners), None)


def _media(db: sqlite3.Connection, folder: Path, reels: dict[str, Reel]) -> None:
    # Первый пригодный кадр ближе к середине, где уже исчезли элементы плеера.
    rows = db.execute(
        """SELECT c.reel_code, c.id, c.has_audio, a.number, a.time_ms, a.size, a.sha256
           FROM captures c JOIN shows s ON s.id=c.show_id AND s.reel_code=c.reel_code
           JOIN artifacts a ON a.capture_id=c.id
           LEFT JOIN media_features f ON f.capture_id=c.id
           WHERE f.files_state IS NULL OR f.files_state='ready'
           ORDER BY c.id, abs(a.number-3), a.number"""
    )
    for row in rows:
        item = reels[row["reel_code"]]
        if row["number"] and item.poster is not None:
            continue
        try:
            locate_file(folder, row["id"], Artifact(*row[3:]))
        except (ValueError, OSError):
            continue
        if row["number"]:
            item.poster = row["number"]
        else:
            item.video = True
            item.audio = bool(row["has_audio"])


def catalog(db: sqlite3.Connection, folder: Path, owner: int | None) -> dict[str, object]:
    reels = {
        row[0]: Reel(*row)
        for row in db.execute(
            """SELECT reel_code, min(observed_at), count(*) FROM shows
               WHERE reel_code IS NOT NULL GROUP BY reel_code ORDER BY min(observed_at) DESC,
               reel_code"""
        )
    }
    for row in db.execute(
        """SELECT s.reel_code, s.caption, coalesce(d.post_time,s.published_at), a.username
           FROM shows s LEFT JOIN detail_checks d ON d.show_id=s.id
           LEFT JOIN show_authors a ON a.show_id=s.id WHERE s.reel_code IS NOT NULL
           ORDER BY s.observed_at DESC, s.id DESC, a.author_index"""
    ):
        item = reels[row[0]]
        item.caption = item.caption or row[1]
        if not item.published or (not instant(item.published) and instant(row[2])):
            item.published = row[2] or item.published
        if row[3] and row[3] not in item.authors:
            item.authors.append(row[3])

    # Последнее значение определяем для каждого счётчика отдельно.
    for row in db.execute(
        """SELECT s.reel_code, m.field, m.value, m.rounded, m.measured_at
           FROM measurements m JOIN shows s ON s.id=m.show_id
           ORDER BY m.measured_at, m.show_id"""
    ):
        reels[row[0]].metrics[row[1]] = {"value": row[2], "rounded": bool(row[3]), "at": row[4]}
    for row in db.execute(
        """SELECT reel_code, rating, reason, custom_reason, note FROM current_feedback
           WHERE recipient_id=?""",
        (owner,),
    ):
        if row[0] in reels:  # Пример по ссылке может прийти до первого показа.
            item = reels[row[0]]
            item.rating = row[1]
            item.reason = row[3] or REASONS.get(row[2])
            item.note = row[4]
    for row in db.execute(
        """SELECT c.reel_code, t.status FROM transcripts t
           JOIN captures c ON c.id=t.capture_id ORDER BY t.job_id"""
    ):
        reels[row[0]].speech = row[1]
    for row in db.execute(
        """SELECT c.reel_code, j.decision FROM judgments j
           JOIN preference_versions v ON v.id=j.version_id JOIN captures c ON c.id=j.capture_id
           WHERE v.recipient_id=? ORDER BY j.created_at, j.job_id""",
        (owner,),
    ):
        reels[row[0]].decision = row[1]
    _media(db, folder, reels)
    stats = db.execute(
        """SELECT count(DISTINCT session_id) AS sessions,
           count(*) FILTER (WHERE reel_code IS NULL) AS skipped FROM shows"""
    ).fetchone()
    return {**dict(stats), "items": list(reels.values())}


def details(db: sqlite3.Connection, code: str, owner: int | None) -> dict[str, object] | None:
    if not db.execute("SELECT 1 FROM publications WHERE reel_code=?", (code,)).fetchone():
        return None
    history = db.execute(
        """SELECT m.field, m.value, m.rounded, m.raw, m.source, m.measured_at AS at
           FROM shows s JOIN measurements m ON m.show_id=s.id
           WHERE s.reel_code=? ORDER BY m.measured_at, m.show_id, m.field""",
        (code,),
    )
    transcript = db.execute(
        """SELECT t.segments FROM transcripts t JOIN captures c ON c.id=t.capture_id
           WHERE c.reel_code=? ORDER BY t.job_id DESC LIMIT 1""",
        (code,),
    ).fetchone()
    judgment = db.execute(
        """SELECT j.decision, j.reason, j.created_at, j.interaction, j.frames, j.quotes, j.missing
           FROM judgments j JOIN preference_versions v ON v.id=j.version_id
           JOIN captures c ON c.id=j.capture_id WHERE c.reel_code=? AND v.recipient_id=?
           ORDER BY j.created_at DESC, j.job_id DESC LIMIT 1""",
        (code, owner),
    ).fetchone()
    result = dict(judgment) if judgment else None
    if result:
        for key in ("frames", "quotes", "missing"):
            result[key] = json.loads(result[key])
    return {
        "history": [{**dict(m), "rounded": bool(m["rounded"])} for m in history],
        "segments": json.loads(transcript[0]) if transcript else [],
        "judgment": result,
    }


def media_file(db: sqlite3.Connection, code: str, number: int) -> tuple[str, Artifact]:
    row = db.execute("SELECT id FROM captures WHERE reel_code=?", (code,)).fetchone()
    if row:
        capture, files = manifest(db, row[0])
        if capture["reel_code"] == code and capture["files_state"] in (None, "ready"):
            for file in files:
                if file.number == number:
                    return row[0], file
    raise ValueError("Запись недоступна")
