"""Входной фильтр для ленты. Пробу речи не записываем в историю расшифровок."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from hashlib import blake2b
from io import BytesIO
from typing import TYPE_CHECKING, Literal

import numpy as np

from reels.adapters.media.scene import preview_vector
from reels.adapters.media.speech import decode_audio, load_model
from reels.application.collector import PreviewUnavailable
from reels.application.media import (
    InvalidCapture,
    ModelUnavailable,
    plausible_english,
    unpack_vector,
)
from reels.domain.preferences import SCENE_NEIGHBORS, Example, Vector, plausible_scene

if TYPE_CHECKING:
    from faster_whisper.transcribe import Segment, TranscriptionInfo  # type: ignore[import-untyped]

_COMPACT_SCRIPTS = {
    "zh": r"[\u3400-\u9fff]",
    "yue": r"[\u3400-\u9fff]",
    "ja": r"[\u3040-\u30ff\u3400-\u9fff]",
    "th": r"[\u0e00-\u0e7f]",
    "lo": r"[\u0e80-\u0eff]",
    "km": r"[\u1780-\u17ff]",
    "my": r"[\u1000-\u109f]",
}


def _confirmed_language(info: TranscriptionInfo, segments: Iterable[Segment]) -> str | None:
    """Для изменения рекомендаций одного распознавания языка на шуме недостаточно."""
    language: str = info.language
    if (
        not re.fullmatch("[a-z]{2,3}", language)
        or language in {"en", "und", "xx"}
        or not 0.90 <= info.language_probability <= 1
        or not 0.8 <= info.duration_after_vad <= info.duration
    ):
        return None

    phrases: list[str] = []
    end = duration = 0.0
    for part in segments:
        if not (
            end <= part.start < part.end <= info.duration + 0.05
            and 0 <= part.no_speech_prob < 0.25
            and -0.8 <= part.avg_logprob <= 0
            and 0 < part.compression_ratio <= 2.4
            and 0 <= part.temperature <= 0.2
        ):
            return None
        end = part.end
        duration += end - part.start
        phrase = unicodedata.normalize("NFKC", part.text).strip().casefold()
        if not phrase or phrase in phrases or plausible_english(phrase):
            return None
        phrases.append(phrase)

    text = " ".join(phrases)
    if (
        duration < 0.8
        or plausible_english(text)
        or re.search(
            r"спасибо за (?:просмотр|внимание)|субтитр|продолжение следует"
            r"|thanks? (?:you )?for watching|gracias por ver|字幕|ご視聴ありがとう|[♪♫\[\]<>]",
            text,
        )
    ):
        return None
    words = re.findall(r"[^\W\d_]+", text)
    letters = "".join(words)
    if len(set(letters)) < 5 or len(letters) > 25 * duration:
        return None
    # В этих письменностях слова могут не разделяться пробелами.
    if script := _COMPACT_SCRIPTS.get(language):
        return language if len(re.findall(script, letters)) >= 8 else None
    if language in {"ru", "uk", "be", "bg", "mk"}:
        if len(re.findall(r"[\u0400-\u04ff]", letters)) < 0.8 * len(letters):
            return None
    if len(letters) < 10 or len(set(words)) < 3 or len(words) >= 2 * len(set(words)):
        return None
    return language


class EnglishPreview:
    def __init__(self, examples: list[Example]):
        good = sum(x.positive for x in examples)
        self.examples = examples
        self._last_foreign: tuple[bytes, str | None] | None = None
        self.compare = min(good, len(examples) - good) >= SCENE_NEIGHBORS and all(
            x.signature.scene is not None for x in examples
        )
        try:
            self.model = load_model()
        except ModelUnavailable:
            # Для отсутствующих весов у обработчика есть отдельный статус model_required.
            raise
        except (RuntimeError, ValueError, OSError) as exc:
            raise PreviewUnavailable("Не удалось запустить локальную проверку речи") from exc

    def vector(self, jpeg: bytes) -> Vector | None:
        vector = preview_vector(jpeg) if self.compare else None
        return unpack_vector(vector) if vector is not None else None

    def scene(self, jpeg: bytes) -> bool:
        vector = self.vector(jpeg)
        return vector is None or plausible_scene(vector, self.examples)

    def speech(self, clip: bytes) -> Literal["english", "other", "unclear"]:
        self._last_foreign = None
        try:
            _, signal = decode_audio(BytesIO(clip))
        except InvalidCapture:
            return "unclear"
        if np.max(np.abs(signal)) < 1 / 32768:
            return "unclear"
        try:
            segments, info = self.model.transcribe(
                signal, beam_size=1, vad_filter=True, condition_on_previous_text=False
            )
            if info.language != "en":
                try:
                    language = _confirmed_language(info, segments)
                except Exception:
                    # Ленивый декодер мог оборваться. Не действуем по частичной расшифровке.
                    language = None
                self._last_foreign = (blake2b(clip, digest_size=16).digest(), language)
                return "other" if info.language_probability >= 0.55 else "unclear"
            if plausible_english(" ".join(part.text for part in segments)):
                return "english"
            return "unclear"
        except Exception as exc:
            raise PreviewUnavailable("Не удалось проверить речь в начале ролика") from exc

    def foreign_language(self, clip: bytes) -> str | None:
        """Повторно используем только код языка последней пробы без аудио и текста."""
        key = blake2b(clip, digest_size=16).digest()
        if self._last_foreign is None or self._last_foreign[0] != key:
            self.speech(clip)
        return self._last_foreign[1] if self._last_foreign is not None else None
