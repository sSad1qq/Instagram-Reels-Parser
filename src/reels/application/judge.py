"""Вход оценки одного ролика. В заданиях остаются только версии и отпечатки."""

import json
import re
from dataclasses import asdict, dataclass
from hashlib import sha256
from typing import Protocol

from reels.application.collector import Artifact
from reels.application.jobs import JobSpec, PauseReason
from reels.application.media import Segment, Transcript
from reels.domain.preferences import InteractionGuide

MODEL = "gpt-6.2-sol"
ANALYSIS_VERSION = "judge-v2"


def check_model(model: str) -> None:
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}", model):
        raise ValueError("Недопустимое имя модели")


class Paused(Exception):
    def __init__(self, reason: PauseReason):
        self.reason = reason


class ExecutionError(Exception):
    """Временный сбой исполнителя. Диагностика процесса может содержать личные данные."""


class InvalidAnswer(Exception):
    """Ответ не подтверждается переданными материалами."""


@dataclass(frozen=True)
class Frame:
    number: int
    time_ms: int


@dataclass(frozen=True)
class Verdict:
    reel_code: str
    decision: str
    reason: str
    frames: tuple[Frame, ...]
    quotes: tuple[Segment, ...]
    missing: tuple[str, ...]


@dataclass(frozen=True)
class InteractionVerdict(Verdict):
    interaction: str
    adult_flirt: bool


@dataclass(frozen=True, repr=False)
class Candidate:
    reel_code: str
    frames: tuple[Artifact, ...]
    speech: Transcript
    caption: str | None
    metrics: list[dict[str, object]]
    examples: list[dict[str, object]]
    guide: InteractionGuide | None = None
    english_only: bool = False
    require_innuendo: bool = False

    def payload(self) -> str:
        data = {
            "reel_code": self.reel_code,
            "frames": [{"number": f.number, "time_ms": f.time_ms} for f in self.frames],
            "speech": asdict(self.speech),
            "caption": self.caption,
            "metrics": self.metrics,
            "examples": self.examples,
        }
        if self.guide is not None:
            data["interaction_profile"] = asdict(self.guide)
        if self.english_only:
            if self.guide is None:
                raise ValueError("Для отбора английской речи нужен режим общения")
            data["spoken_language"] = "en"
        if self.require_innuendo:
            if not self.english_only:
                raise ValueError("Для проверки подтекста нужен английский диалог")
            data["required_interaction"] = "adult_man_and_woman_dialogue_with_sexual_subtext"
        return json.dumps(data, ensure_ascii=False, sort_keys=True, allow_nan=False)

    def spec(self, capture: str, version: int, speech_job: int, model: str) -> JobSpec:
        digest = sha256(self.payload().encode())
        for frame in self.frames:
            digest.update(frame.checksum.encode())
        return JobSpec(
            "judge",
            self.reel_code,
            {
                "capture": capture,
                "preferences": str(version),
                "speech": str(speech_job),
                "analysis": ANALYSIS_VERSION,
                "model": model,
                "packet": digest.hexdigest(),
            },
        )


class Executor(Protocol):
    def check_login(self) -> None: ...

    def evaluate(self, candidate: Candidate, images: tuple[bytes, ...], model: str) -> bytes: ...
