"""Контракты очереди и правила повторной обработки одного Reel."""

import json
from dataclasses import dataclass
from typing import Literal

RETRY_DELAYS_MS = (30_000, 60_000)
MAX_ATTEMPTS = 1 + len(RETRY_DELAYS_MS)
State = Literal["pending", "running", "done", "review", "needs_capture"]
PauseReason = Literal["login_required", "quota_exhausted"]


class LeaseLost(Exception):
    """Срок выдачи истёк или задание уже передано другому исполнителю."""


def check_id(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or "/" in value or "\\" in value:
        raise ValueError("Нужен непустой идентификатор без пути к файлу")


@dataclass(frozen=True)
class JobSpec:
    stage: str
    reel_code: str
    inputs: dict[str, str]

    def encoded_inputs(self) -> str:
        """Передаём только значимые для этапа версии и идентификаторы."""
        check_id(self.stage)
        check_id(self.reel_code)
        if not self.inputs:
            raise ValueError("Укажите входные данные этапа")
        for field, value in self.inputs.items():
            check_id(field)
            check_id(value)
        return json.dumps(self.inputs, sort_keys=True, separators=(",", ":"))


@dataclass(frozen=True)
class Job:
    id: int
    spec: JobSpec
    state: State
    attempts: int
    available_at_ms: int | None
    lease_until_ms: int | None
    result_id: str | None
    reason: str | None


@dataclass(frozen=True)
class Lease:
    job_id: int
    number: int
    spec: JobSpec
    until_ms: int


def retry_at(now_ms: int, attempts: int) -> int | None:
    """После последней попытки решение принимает владелец."""
    if attempts < 1:
        raise ValueError("Повтор возможен только после попытки обработки")
    if attempts >= MAX_ATTEMPTS:
        return None
    return now_ms + RETRY_DELAYS_MS[attempts - 1]
