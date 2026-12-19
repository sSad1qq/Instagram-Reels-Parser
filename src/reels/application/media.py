"""Данные между очередью, локальными обработчиками и будущим отбором."""

import math
import re
import struct
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from hashlib import blake2b
from pathlib import Path
from typing import Literal

from reels.application.jobs import JobSpec

FEATURE_VERSION = "rgb-edges8-ngrams-v1"
SCENE_VERSION = "vision-feature-print-2-fit-mean-v1"
SCENE_VECTOR_SIZE = 768
FRAME_VECTOR_SIZE = 8 * 8 * 3 + 2 * 8 * 7
CAPTION_VECTOR_SIZE = 1024
SPEECH_VERSION = "whisper-small-int8-vad-v1"


class InvalidCapture(Exception):
    """Для продолжения нужны исправные исходники."""


class ModelUnavailable(ValueError):
    """Нет локальной модели. Задание останется в очереди."""


class RecognitionError(Exception):
    """Ошибка распознавания не означает отсутствие речи."""


@dataclass(frozen=True)
class TimedFile:
    number: int
    time_ms: int
    path: Path


@dataclass(frozen=True)
class Source:
    frames: tuple[TimedFile, ...]
    caption: str | None
    clip: TimedFile | None
    has_audio: bool


@dataclass(frozen=True)
class Features:
    frames: dict[int, bytes]
    caption: bytes | None
    video_frames: int
    audio_available: bool
    scene: bytes | None = None


@dataclass(frozen=True)
class Segment:
    start_ms: int
    end_ms: int
    text: str


@dataclass(frozen=True)
class Transcript:
    status: Literal["speech", "silence", "no_speech", "unavailable"]
    segments: tuple[Segment, ...] = ()


_ENGLISH_WORDS = frozenset(
    """a an the and or but so if because with from to of this that these those
    i me my mine we us our you your yours he she they him her their it there
    who what where when why how which can could should would will do does did
    have has had is are was were am be been going get got yes yeah okay hey
    hi hello please thank thanks sorry excuse really right want like love know
    look tell let just good here now not don didn gonna wanna""".split()
)


def plausible_english(text: str) -> bool:
    """Грубая проверка расшифровки. Смысл реплик и язык дальше проверяет модель."""
    words = re.findall(r"[^\W\d_]+", text.casefold())
    latin = [word for word in words if word.isascii()]
    # На музыке и паузах распознавание иногда возвращает только фразу из титров.
    if " ".join(latin) in {"thanks for watching", "thank you for watching", "thank you"}:
        return False
    return (
        len(set(latin)) >= 3
        and len(latin) >= 0.8 * len(words)
        and not _ENGLISH_WORDS.isdisjoint(latin)
    )


def speech_spec(code: str, capture_id: str) -> JobSpec:
    # Исправление оценки в Telegram не меняет ни запись, ни версию распознавания.
    return JobSpec("speech", code, {"capture": capture_id, "version": SPEECH_VERSION})


def pack_vector(values: Iterable[float]) -> bytes:
    """Единичный вектор float32, формат не зависит от архитектуры компьютера."""
    data = list(values)
    norm = math.hypot(*data)
    if not norm or not math.isfinite(norm):
        raise ValueError("Нет пригодных признаков")
    return struct.pack(f"<{len(data)}f", *(x / norm for x in data))


def unpack_vector(data: bytes) -> tuple[float, ...]:
    return struct.unpack(f"<{len(data) // 4}f", data)


def caption_vector(caption: str | None) -> bytes | None:
    """Слова и триграммы. Общий словарь для разных запусков не нужен."""
    words = re.findall(r"\w+", unicodedata.normalize("NFKC", caption or "").casefold())
    if not words:
        return None
    bins = [0.0] * CAPTION_VECTOR_SIZE
    for word in words:
        padded = f" {word} "
        for token in [word, *(padded[i : i + 3] for i in range(len(word)))]:
            digest = blake2b(token.encode(), digest_size=2).digest()
            key = int.from_bytes(digest)
            bins[key % len(bins)] += 1 if key & 0x8000 else -1
    return pack_vector(bins) if any(bins) else None
