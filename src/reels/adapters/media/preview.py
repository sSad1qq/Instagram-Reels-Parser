"""Входной фильтр для ленты. Пробу речи не записываем в историю расшифровок."""

from io import BytesIO
from typing import Literal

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


class EnglishPreview:
    def __init__(self, examples: list[Example]):
        good = sum(x.positive for x in examples)
        self.examples = examples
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
                return "other" if info.language_probability >= 0.55 else "unclear"
            if plausible_english(" ".join(part.text for part in segments)):
                return "english"
            return "unclear"
        except Exception as exc:
            raise PreviewUnavailable("Не удалось проверить речь в начале ролика") from exc
