"""Постоянная очередь. Каждый исполнитель использует своё подключение SQLite."""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from time import time_ns
from typing import Literal

from reels.adapters.sqlite.database import transaction
from reels.adapters.sqlite.storage import save_sample
from reels.application.jobs import (
    MAX_ATTEMPTS,
    Job,
    JobSpec,
    Lease,
    LeaseLost,
    PauseReason,
    check_id,
    retry_at,
)
from reels.application.probe import Sample
from reels.application.storage import SaveResult


def _now_ms() -> int:
    return time_ns() // 1_000_000


def _deadline(now: int, seconds: int) -> int:
    if type(seconds) is not int or seconds <= 0:
        raise ValueError("Укажите положительный срок выдачи в целых секундах")
    return now + seconds * 1000


def _spec(row: sqlite3.Row) -> JobSpec:
    return JobSpec(row["stage"], row["reel_code"], json.loads(row["inputs"]))


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=row["id"],
        spec=_spec(row),
        state=row["state"],
        attempts=row["attempts"],
        available_at_ms=row["available_at_ms"],
        lease_until_ms=row["lease_until_ms"],
        result_id=row["result_id"],
        reason=row["reason"],
    )


class JobQueue:
    def __init__(self, db: sqlite3.Connection, *, clock_ms: Callable[[], int] = _now_ms):
        self.db = db
        self.clock_ms = clock_ms

    def get(self, job_id: int) -> Job:
        row = self.db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError(job_id)
        return _job(row)

    def enqueue(self, spec: JobSpec) -> Job:
        """Повтор возвращает прежнее задание, включая уже готовый результат."""
        inputs = spec.encoded_inputs()
        key = (spec.stage, spec.reel_code, sha256(inputs.encode()).hexdigest())
        with transaction(self.db):
            self.db.execute(
                """INSERT INTO jobs (stage, reel_code, input_hash, inputs, state, available_at_ms)
                   VALUES (?, ?, ?, ?, 'pending', ?)
                   ON CONFLICT (stage, reel_code, input_hash) DO NOTHING""",
                (*key, inputs, self.clock_ms()),
            )
            row = self.db.execute(
                "SELECT * FROM jobs WHERE stage = ? AND reel_code = ? AND input_hash = ?", key
            ).fetchone()
            return _job(row)

    def save_and_enqueue(
        self, session_id: str, sample: Sample, *, stage: str, inputs: dict[str, str]
    ) -> tuple[SaveResult, Job | None]:
        """Сохраняем показ и первое задание вместе. Пропуски не анализируем."""
        with transaction(self.db):
            saved = save_sample(self.db, session_id, sample)
            if not sample.observation:
                return saved, None
            return saved, self.enqueue(JobSpec(stage, sample.observation.reel_code, inputs))

    def recover_expired(self) -> int:
        """Вернуть прерванные задания в очередь, исчерпавшие попытки — на проверку."""
        with transaction(self.db):
            return self._recover_expired(self.clock_ms())

    def _recover_expired(self, now: int) -> int:
        return self.db.execute(
            """UPDATE jobs
               SET state = CASE WHEN attempts >= ? THEN 'review' ELSE 'pending' END,
                   available_at_ms = CASE WHEN attempts < ? THEN ? END,
                   lease_until_ms = NULL, reason = 'Истёк срок выдачи задания'
               WHERE state = 'running' AND lease_until_ms <= ?""",
            (MAX_ATTEMPTS, MAX_ATTEMPTS, now, now),
        ).rowcount

    def claim(
        self, stage: str, *, lease_seconds: int, job_id: int | None = None, probe: bool = False
    ) -> Lease | None:
        """Выдача должна завершиться до начала обработки и любых внешних вызовов."""
        if self.db.in_transaction:
            raise RuntimeError("Выдача задания требует отдельной транзакции")
        with transaction(self.db):
            # Проверка после паузы не открывает выдачу остальным исполнителям.
            if self.pause_reason(stage) and not probe:
                return None
            now = self.clock_ms()
            until = _deadline(now, lease_seconds)
            self._recover_expired(now)
            row = self.db.execute(
                """SELECT * FROM jobs
                   WHERE stage = ? AND state = 'pending' AND available_at_ms <= ?
                     AND (? IS NULL OR id = ?)
                   ORDER BY available_at_ms, id LIMIT 1""",
                (stage, now, job_id, job_id),
            ).fetchone()
            if row is None:
                return None
            self.db.execute(
                """UPDATE jobs SET state = 'running', available_at_ms = NULL,
                       lease_until_ms = ?, claim_no = claim_no + 1, attempts = attempts + 1
                   WHERE id = ?""",
                (until, row["id"]),
            )
            return Lease(row["id"], row["claim_no"] + 1, _spec(row), until)

    def _active(self, lease: Lease, now: int) -> sqlite3.Row:
        # Вызываем только после BEGIN IMMEDIATE. Ожидание блокировки тоже тратит срок.
        row: sqlite3.Row | None = self.db.execute(
            """SELECT * FROM jobs WHERE id = ? AND state = 'running'
               AND claim_no = ? AND lease_until_ms > ?""",
            (lease.job_id, lease.number, now),
        ).fetchone()
        if row is None or _spec(row) != lease.spec:
            raise LeaseLost(f"Выдача {lease.number} задания {lease.job_id} недействительна")
        return row

    def renew(self, lease: Lease, *, lease_seconds: int) -> Lease:
        with transaction(self.db):
            now = self.clock_ms()
            row = self._active(lease, now)
            until = max(row["lease_until_ms"], _deadline(now, lease_seconds))
            self.db.execute(
                "UPDATE jobs SET lease_until_ms = ? WHERE id = ?", (until, lease.job_id)
            )
            return replace(lease, until_ms=until)

    def complete(
        self, lease: Lease, result_id: str, *, next_job: JobSpec | None = None
    ) -> Job | None:
        """Записать ссылку на результат и при необходимости выдать работу следующему этапу."""
        check_id(result_id)
        with transaction(self.db):
            row = self._active(lease, self.clock_ms())
            self.db.execute(
                """UPDATE jobs SET state = 'done', lease_until_ms = NULL,
                       result_id = ?, reason = NULL WHERE id = ?""",
                (result_id, lease.job_id),
            )
            if next_job is None:
                return None
            if next_job.reel_code != row["reel_code"]:
                raise ValueError("Следующее задание относится к другому ролику")
            return self.enqueue(next_job)

    def fail(
        self,
        lease: Lease,
        reason: str,
        *,
        action: Literal["retry", "review", "needs_capture"] = "retry",
    ) -> None:
        """Сохранять только краткую причину без секретов и содержимого исходных файлов."""
        if not reason.strip():
            raise ValueError("Укажите причину ошибки")
        with transaction(self.db):
            now = self.clock_ms()
            row = self._active(lease, now)
            available = retry_at(now, row["attempts"]) if action == "retry" else None
            state = "pending" if available is not None else "review"
            if action == "needs_capture":
                state = "needs_capture"
            self.db.execute(
                """UPDATE jobs SET state = ?, available_at_ms = ?, lease_until_ms = NULL,
                       reason = ? WHERE id = ?""",
                (state, available, reason, lease.job_id),
            )

    def requeue(self, job_id: int) -> bool:
        """После ручной проверки или восстановления исходника начать новый цикл попыток."""
        with transaction(self.db):
            changed = self.db.execute(
                """UPDATE jobs SET state = 'pending', available_at_ms = ?,
                       attempts = 0, reason = NULL
                   WHERE id = ? AND state IN ('review', 'needs_capture')""",
                (self.clock_ms(), job_id),
            )
            return changed.rowcount == 1

    def release(self, lease: Lease) -> None:
        """Условие запуска изменилось до обработки. Вернуть выдачу без штрафа."""
        with transaction(self.db):
            now = self.clock_ms()
            self._active(lease, now)
            self.db.execute(
                """UPDATE jobs SET state = 'pending', lease_until_ms = NULL,
                       available_at_ms = ?, attempts = attempts - 1 WHERE id = ?""",
                (now, lease.job_id),
            )

    def pause(self, lease: Lease, reason: PauseReason) -> None:
        """Остановить выдачу всего этапа и вернуть текущую попытку без штрафа."""
        with transaction(self.db):
            now = self.clock_ms()
            row = self._active(lease, now)
            self.db.execute(
                """INSERT INTO job_pauses (stage, reason) VALUES (?, ?)
                   ON CONFLICT (stage) DO UPDATE SET reason = excluded.reason,
                       notified = CASE WHEN reason = excluded.reason THEN notified ELSE 0 END""",
                (row["stage"], reason),
            )
            self.db.execute(
                """UPDATE jobs SET state = 'pending', lease_until_ms = NULL,
                       available_at_ms = ?, attempts = attempts - 1 WHERE id = ?""",
                (now, lease.job_id),
            )

    def pause_reason(self, stage: str) -> PauseReason | None:
        row = self.db.execute("SELECT reason FROM job_pauses WHERE stage = ?", (stage,)).fetchone()
        return row["reason"] if row else None

    def resume(self, stage: str) -> None:
        with transaction(self.db):
            self.db.execute("DELETE FROM job_pauses WHERE stage = ?", (stage,))
