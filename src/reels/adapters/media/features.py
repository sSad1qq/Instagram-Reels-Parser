"""Декодирование на месте. Для расчёта признаков модель речи не нужна."""

from pathlib import Path

import av
import numpy as np
from PIL import Image

from reels.adapters.media.scene import scene_vector
from reels.application.media import (
    Features,
    InvalidCapture,
    Source,
    caption_vector,
    pack_vector,
)


def frame_vector(path: Path) -> bytes:
    """Сетка цветов и перепады яркости по двум осям. Учитываем расположение объектов."""
    try:
        with Image.open(path, formats=["JPEG"]) as image:
            if image.width * image.height > 16_000_000:
                raise InvalidCapture
            image.load()
            grid = image.convert("RGB").resize((8, 8), Image.Resampling.BOX)
            rgb = np.asarray(grid, dtype=np.float32) / 255
            light = np.asarray(grid.convert("L"), dtype=np.float32) / 255
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise InvalidCapture from exc
    return pack_vector(
        np.concatenate(
            ((rgb - 0.5).ravel(), np.diff(light, axis=0).ravel(), np.diff(light, axis=1).ravel())
        )
    )


def inspect_clip(path: Path) -> tuple[int, bool]:
    """Запись без видеокадров нельзя принять за исправный WebM."""
    try:
        with av.open(path, format="webm") as container:
            if len(container.streams.video) != 1 or len(container.streams.audio) > 1:
                raise InvalidCapture
            count = 0
            for frame in container.decode(video=0):
                count += 1
                if count > 6_000 or frame.is_corrupt:
                    raise InvalidCapture
            if count == 0:
                raise InvalidCapture
            return count, bool(container.streams.audio)
    except (av.FFmpegError, OSError, ValueError) as exc:
        raise InvalidCapture from exc


def prepare(source: Source) -> Features:
    frames = {f.number: frame_vector(f.path) for f in source.frames}
    count, audio = inspect_clip(source.clip.path) if source.clip else (0, False)
    scene = scene_vector(tuple(f.path for f in source.frames))
    return Features(
        frames, caption_vector(source.caption), count, audio and source.has_audio, scene
    )
