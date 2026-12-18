"""Материалы одного показа. Декодирование и модель выполняются вне транзакции."""

import json
import sqlite3
from dataclasses import asdict
from pathlib import Path

from reels.adapters.artifacts import verify_file
from reels.adapters.sqlite.collector import manifest
from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.jobs import JobQueue
from reels.application.jobs import Job, Lease
from reels.application.media import (
    FEATURE_VERSION,
    SCENE_VERSION,
    SPEECH_VERSION,
    Features,
    InvalidCapture,
    Source,
    TimedFile,
    Transcript,
    speech_spec,
)
from reels.application.probe import FRAME_COUNT


def request_speech(queue: JobQueue, show_id: int) -> Job:
    """Ручной выбор в 09 и точка входа для автоматического отбора в 10."""
    with transaction(queue.db):
        row = queue.db.execute(
            """SELECT c.id, c.reel_code, f.files_state FROM shows s
               JOIN captures c ON c.reel_code = s.reel_code
               JOIN media_features f ON f.capture_id = c.id WHERE s.id = ?""",
            (show_id,),
        ).fetchone()
        if row is None:
            raise ValueError("Нет подготовленного захвата для этого показа")
        if row["files_state"] == "deleting":
            raise ValueError("Завершите прерванную очистку")
        return queue.enqueue(speech_spec(row["reel_code"], row["id"]))


def load_source(db: sqlite3.Connection, folder: Path, lease: Lease) -> Source:
    key = lease.spec.inputs.get("capture", "")
    try:
        row, items = manifest(db, key)
        if row["reel_code"] != lease.spec.reel_code:
            raise InvalidCapture
        if lease.spec.stage == "media":
            if lease.job_id != row["job_id"] or row["files_state"] is not None:
                raise InvalidCapture
        elif lease.spec != speech_spec(row["reel_code"], key) or row["files_state"] is None:
            raise InvalidCapture
        elif not row["audio_available"]:
            return Source((), None, None, False)
        elif row["files_state"] != "ready":
            raise InvalidCapture
        frames = []
        clip = None
        for item in sorted(items, key=lambda a: (a.time_ms, a.number)):
            if item.number and lease.spec.stage == "speech":
                continue
            path = verify_file(folder, key, item)
            file = TimedFile(item.number, item.time_ms, path)
            if item.number:
                frames.append(file)
            else:
                clip = file
        return Source(tuple(frames), row["caption"], clip, bool(row["has_audio"]))
    except (OSError, ValueError) as exc:
        raise InvalidCapture from exc


def save_features(queue: JobQueue, lease: Lease, features: Features) -> None:
    key = lease.spec.inputs["capture"]
    if set(features.frames) != set(range(1, FRAME_COUNT + 1)):
        raise InvalidCapture
    with transaction(queue.db):
        queue.complete(lease, key)
        queue.db.execute(
            """INSERT INTO media_features
               (capture_id, version, caption_vector, video_frames, audio_available)
               VALUES (?, ?, ?, ?, ?)""",
            (
                key,
                FEATURE_VERSION,
                features.caption,
                features.video_frames,
                features.audio_available,
            ),
        )
        queue.db.executemany(
            "INSERT INTO media_frames VALUES (?, ?, ?)",
            ((key, number, vector) for number, vector in features.frames.items()),
        )
        if features.scene is not None:
            save_scene(queue.db, key, features.scene)


def save_scene(db: sqlite3.Connection, key: str, vector: bytes) -> None:
    db.execute(
        """INSERT INTO scene_features(capture_id, version, vector) VALUES (?, ?, ?)
           ON CONFLICT(capture_id) DO UPDATE
           SET version=excluded.version, vector=excluded.vector""",
        (key, SCENE_VERSION, vector),
    )


def save_transcript(queue: JobQueue, lease: Lease, result: Transcript) -> None:
    encoded = json.dumps([asdict(s) for s in result.segments], ensure_ascii=False)
    with transaction(queue.db):
        queue.complete(lease, str(lease.job_id))
        queue.db.execute(
            "INSERT INTO transcripts VALUES (?, ?, ?, ?, ?)",
            (lease.job_id, lease.spec.inputs["capture"], SPEECH_VERSION, result.status, encoded),
        )


def media_status(db: sqlite3.Connection, limit: int) -> list[dict[str, object]]:
    """Диагностика без кода публикации, подписи и текста реплик."""
    rows = db.execute(
        """SELECT c.show_id AS show, j.state AS preparation, j.reason AS preparation_error,
                  f.files_state AS files, k.state AS cleanup, k.reason AS cleanup_error,
                  f.video_frames, f.audio_available,
                  (SELECT count(*) FROM media_frames m WHERE m.capture_id = c.id) AS frames,
                  coalesce(t.status, s.state) AS speech, s.reason AS speech_error
           FROM captures c JOIN jobs j ON j.id = c.job_id
           LEFT JOIN media_features f ON f.capture_id = c.id
           LEFT JOIN jobs k ON k.stage = 'cleanup' AND k.reel_code = c.reel_code
              AND json_extract(k.inputs, '$.capture') = c.id
           LEFT JOIN jobs s ON s.stage = 'speech' AND s.reel_code = c.reel_code
              AND json_extract(s.inputs, '$.capture') = c.id
              AND json_extract(s.inputs, '$.version') = ?
           LEFT JOIN transcripts t ON t.job_id = s.id
           ORDER BY c.show_id DESC LIMIT ?""",
        (SPEECH_VERSION, limit),
    )
    return [dict(row) for row in rows]


def timeline(db: sqlite3.Connection, show_id: int) -> dict[str, object]:
    """По явному запросу владельца вернуть кадры и текст одного ролика на шкале плеера."""
    row = db.execute(
        """SELECT c.id, c.show_id, f.files_state, t.status, t.segments
           FROM shows s JOIN captures c ON c.reel_code = s.reel_code
           JOIN media_features f ON f.capture_id = c.id
           LEFT JOIN transcripts t ON t.capture_id = c.id AND t.version = ?
           WHERE s.id = ?""",
        (SPEECH_VERSION, show_id),
    ).fetchone()
    if row is None:
        raise ValueError("Нет подготовленного захвата для этого показа")
    frames = db.execute(
        """SELECT number, time_ms FROM prepared_frames
           WHERE capture_id = ? ORDER BY time_ms, number""",
        (row["id"],),
    )
    return {
        "show": row["show_id"],
        "files": row["files_state"],
        "frames": [dict(f) for f in frames],
        "speech": row["status"],
        "segments": json.loads(row["segments"]) if row["segments"] else None,
    }
