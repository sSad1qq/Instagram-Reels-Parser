"""Одна запись медиа на Reel и отдельный замер на каждый показ."""

import json
import shutil
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from reels.adapters.artifacts import (
    check_space,
    media_directory,
    publish,
    recover_files,
    verify_file,
)
from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.events import event
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.storage import save_sample
from reels.application.collector import Artifact, Capture, CollectionPaused, Limits, ManualPause
from reels.application.jobs import JobSpec
from reels.application.probe import FRAME_COUNT
from reels.application.storage import SaveResult


def pause_source(db: sqlite3.Connection, reason: str) -> None:
    db.execute(
        "INSERT INTO collector_pause VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET reason = ?",
        (reason, reason),
    )


def source_pause_reason(db: sqlite3.Connection) -> str | None:
    row = db.execute("SELECT reason FROM collector_pause WHERE id = 1").fetchone()
    return row[0] if row else None


class CollectorStore:
    """У процесса один писатель файлов. Блокировку держит runtime до закрытия браузера."""

    def __init__(self, db: sqlite3.Connection, root: Path, limits: Limits):
        self.db = db
        self.limits = limits
        self.folder = media_directory(root)
        self.used = recover_files(self.folder, self._registered)

    def _registered(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM captures WHERE id = ?", (key,)).fetchone() is not None

    def pause(self, reason: str) -> None:
        pause_source(self.db, reason)

    def paused(self) -> str | None:
        return source_pause_reason(self.db)

    def backlog(self) -> int:
        row = self.db.execute("SELECT count(*) FROM jobs WHERE state IN ('pending', 'running')")
        return int(row.fetchone()[0])

    def _check_queue(self) -> None:
        if self.backlog() >= self.limits.queue:
            raise CollectionPaused("Достигнут лимит очереди")

    def ready(self, *, resume: bool = False) -> None:
        if not resume and (reason := self.paused()):
            raise CollectionPaused(
                f"Источник на паузе — {reason} Проверьте вход и укажите --resume"
            )
        if not collection_enabled(self.db):
            raise ManualPause("Ручная пауза. Ожидаю /resume")
        self._check_queue()
        if self.used >= self.limits.media_bytes:
            raise CollectionPaused("Достигнут лимит файлов")
        check_space(self.folder)

    def known(self, code: str) -> bool:
        return (
            self.db.execute("SELECT 1 FROM captures WHERE reel_code = ?", (code,)).fetchone()
            is not None
        )

    def _save_show(self, session: str, capture: Capture) -> SaveResult:
        result = save_sample(self.db, session, capture.sample)
        feed = capture.feed
        if feed and result in ("new_reel", "new_show", "skipped"):
            event(
                self.db,
                session,
                "feed",
                feed.action,
                rule_id=feed.rule_id,
                position=capture.sample.position,
                elapsed_ms=feed.elapsed_ms,
                tail_ms=feed.tail_ms,
                **{"tail_" + feed.tail: 1},
            )
        return result

    def save(
        self, session: str, capture: Capture, *, resume: bool = False
    ) -> tuple[SaveResult, int]:
        """Второе число — количество новых файлов. Долгие операции идут вне транзакции."""
        if self.db.in_transaction:
            raise RuntimeError("Для захвата нужна отдельная транзакция")
        sample = capture.sample
        capture.validate()
        obs = sample.observation
        if not obs:
            with transaction(self.db):
                return self._save_show(session, capture), 0

        info: list[Artifact] = []
        key = uuid4().hex
        if not self.known(obs.reel_code):
            size = sum(len(file.data) for file in capture.files)
            if self.used + size > self.limits.media_bytes:
                raise CollectionPaused("Достигнут лимит файлов")
            check_space(self.folder, size)
            info = publish(self.folder, key, capture.files)

        try:
            with transaction(self.db):
                result = self._save_show(session, capture)
                if info and not self.known(obs.reel_code):
                    self._check_queue()
                    job = JobQueue(self.db).enqueue(
                        JobSpec("media", obs.reel_code, {"capture": key})
                    )
                    until = datetime.now(UTC) + timedelta(days=1)
                    self.db.execute(
                        """INSERT INTO captures
                           (id, reel_code, show_id, job_id, has_audio, keep_until)
                           SELECT ?, reel_code, id, ?, ?, ? FROM shows
                           WHERE session_id = ? AND position = ?""",
                        (
                            key,
                            job.id,
                            capture.has_audio,
                            until.isoformat(),
                            session,
                            sample.position,
                        ),
                    )
                    self.db.executemany(
                        """INSERT INTO artifacts (capture_id, number, time_ms, size, sha256)
                           VALUES (?, ?, ?, ?, ?)""",
                        ((key, f.number, f.time_ms, f.size, f.checksum) for f in info),
                    )
                if resume:
                    self.db.execute("DELETE FROM collector_pause WHERE id = 1")
        finally:
            # При прерывании сразу после COMMIT результат уже может быть виден исполнителю.
            if info and not self._registered(key):
                shutil.rmtree(self.folder / key)
                info = []
        self.used += sum(file.size for file in info)
        return result, len(info)


def artifacts(db: sqlite3.Connection, key: str) -> list[Artifact]:
    rows = db.execute(
        """SELECT number, time_ms, size, sha256 FROM artifacts
           WHERE capture_id = ? ORDER BY number""",
        (key,),
    )
    return [Artifact(*row) for row in rows]


def manifest(db: sqlite3.Connection, key: str) -> tuple[sqlite3.Row, list[Artifact]]:
    group = db.execute(
        """SELECT c.*, s.reel_code AS shown, s.caption, j.reel_code AS queued,
                  j.stage, j.inputs, j.input_hash, f.files_state, f.audio_available
           FROM captures c JOIN shows s ON s.id = c.show_id JOIN jobs j ON j.id = c.job_id
           LEFT JOIN media_features f ON f.capture_id = c.id WHERE c.id = ?""",
        (key,),
    ).fetchone()
    if group is None:
        raise ValueError("Нет захвата для задания")
    if not (
        group["reel_code"] == group["shown"] == group["queued"]
        and group["stage"] == "media"
        and json.loads(group["inputs"]) == {"capture": key}
        and sha256(group["inputs"].encode()).hexdigest() == group["input_hash"]
    ):
        raise ValueError(f"Неверная связь с показом у задания {group['job_id']}")
    items = artifacts(db, key)
    first = 1 if group["has_audio"] is None else 0
    if [item.number for item in items] != list(range(first, FRAME_COUNT + 1)):
        raise ValueError(f"Неполный комплект файлов у задания {group['job_id']}")
    if group["files_state"] is not None:
        count = db.execute(
            "SELECT count(*) FROM media_frames WHERE capture_id = ?", (key,)
        ).fetchone()[0]
        if count != FRAME_COUNT:
            raise ValueError(f"Неполный набор признаков у задания {group['job_id']}")
    return group, items


def verify_captures(
    db: sqlite3.Connection, folder: Path, *, on_file: Callable[[Path], None] | None = None
) -> dict[str, int]:
    """Сверяем идентификаторы из заданий со снимком реестра, затем читаем файлы без блокировки."""
    # У старых заданий из схемы 2 могли быть другие входы. Ссылки на захват
    # проверяем и в обратную сторону, даже если его строка исчезла целиком.
    for job in db.execute(
        """SELECT j.id, j.inputs FROM jobs j LEFT JOIN captures c ON c.job_id = j.id
           WHERE j.stage = 'media' AND c.id IS NULL"""
    ):
        inputs = json.loads(job["inputs"])
        if isinstance(inputs, dict) and "capture" in inputs:
            raise ValueError(f"Нет захвата для задания {job['id']}")
    groups = db.execute("SELECT id FROM captures").fetchall()
    total = videos = size = 0
    for (key,) in groups:
        group, items = manifest(db, key)
        if group["files_state"] == "deleting":
            raise ValueError("Прервана очистка. Повторите media cleanup --apply")
        if group["files_state"] == "deleted":
            if (folder / key).exists() or (folder / key).is_symlink():
                raise ValueError("После очистки остались файлы")
            continue
        for item in items:
            try:
                path = verify_file(folder, key, item)
            except ValueError as exc:
                raise ValueError(f"Задание {group['job_id']}, файл {item.number} — {exc}") from exc
            if on_file is not None:
                on_file(path)
            size += item.size
            total += 1
            videos += int(item.number == 0)
    return {"captures": len(groups), "files": total, "videos": videos, "media_bytes": size}
