"""Данные одного захвата. Код ролика и файлы не попадают в журнал запуска."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from reels.application.probe import FRAME_COUNT, Sample
from reels.domain.feed import FeedPolicy, FeedResult
from reels.domain.preferences import Vector

QUEUE_LIMIT = 100
CLIP_SECONDS = 30
MAX_CLIP_BYTES = 24 * 1024 * 1024
MAX_MEDIA_BYTES = 5_000_000_000


class Preview(Protocol):
    """Короткая проверка только выбранного плеера, без файлов и сетевых запросов."""

    def scene(self, jpeg: bytes) -> bool: ...

    def speech(self, clip: bytes) -> Literal["english", "other", "unclear"]: ...


@dataclass(frozen=True)
class OwnerVote:
    positive: bool
    claim: Callable[[], bool] | None = None
    finish: Callable[[str], None] | None = None


@dataclass(frozen=True)
class AdaptivePreview:
    policy: FeedPolicy
    vector: Callable[[bytes], Vector | None]
    preview: Preview
    vote: Callable[[str], OwnerVote | None] | None = None
    dismiss: Callable[[str, str], OwnerVote | None] | None = None


class CollectionPaused(Exception):
    """Нельзя начинать следующий захват."""


class ManualPause(CollectionPaused):
    """Партию можно продолжить после команды владельца."""


class PreviewUnavailable(CollectionPaused):
    """Не начинаем полную запись, если обязательная проверка не работает."""


@dataclass(frozen=True)
class MediaFile:
    # Номер 0 зарезервирован для видео, кадры нумеруются с единицы.
    number: int
    time_ms: int
    data: bytes

    def validate(self) -> None:
        if self.time_ms < 0:
            raise ValueError("Отрицательное время в плеере")
        if self.number == 0:
            if not self.data.startswith(b"\x1aE\xdf\xa3") or len(self.data) > MAX_CLIP_BYTES:
                raise ValueError("Повреждённая или слишком большая запись WebM")
        elif not (self.data.startswith(b"\xff\xd8") and self.data.endswith(b"\xff\xd9")):
            raise ValueError("Повреждённый кадр JPEG")


@dataclass(frozen=True)
class Capture:
    sample: Sample
    files: tuple[MediaFile, ...] = ()
    has_audio: bool | None = None
    recording_issues: tuple[str, ...] = ()
    feed: FeedResult | None = None

    def validate(self) -> None:
        if self.sample.observation is None:
            if self.files or self.has_audio is not None:
                raise ValueError("У пропуска не должно быть файлов")
            return
        if not self.sample.media or not self.sample.media.playing:
            raise ValueError("Нет подтверждения воспроизведения")
        first = 1 if self.has_audio is None else 0
        if [f.number for f in self.files] != list(range(first, FRAME_COUNT + 1)):
            raise ValueError("Неполный комплект файлов показа")
        for file in self.files:
            file.validate()


@dataclass(frozen=True)
class Artifact:
    number: int
    time_ms: int
    size: int
    checksum: str


@dataclass(frozen=True)
class Limits:
    queue: int = QUEUE_LIMIT
    media_bytes: int = MAX_MEDIA_BYTES

    def __post_init__(self) -> None:
        if self.queue < 1 or self.media_bytes < 1:
            raise ValueError("Лимиты очереди и файлов должны быть положительными")
