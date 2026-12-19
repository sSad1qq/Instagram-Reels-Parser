"""Необязательное локальное сравнение сцен на Mac с установленным Swift."""

import math
import subprocess
import sys
from base64 import b64decode, b64encode
from functools import cache
from importlib.resources import as_file, files
from pathlib import Path

from reels.application.media import SCENE_VECTOR_SIZE, pack_vector, unpack_vector
from reels.application.probe import FRAME_COUNT


@cache
def available() -> bool:
    if sys.platform != "darwin" or not Path("/usr/bin/swift").is_file():
        return False
    try:
        # Не запускать предложение установки инструментов разработчика.
        check = subprocess.run(
            ["/usr/bin/xcode-select", "-p"], capture_output=True, timeout=5, check=False
        )
        return check.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _mean(output: bytes, count: int = FRAME_COUNT) -> bytes:
    lines = output.splitlines()
    if len(lines) != count:
        raise ValueError("Неполный набор признаков сцены")
    vectors = []
    for line in lines:
        raw = b64decode(line, validate=True)
        if len(raw) != SCENE_VECTOR_SIZE * 4:
            raise ValueError("Неподдерживаемый размер признаков сцены")
        vector = unpack_vector(raw)
        if not math.isclose(math.hypot(*vector), 1.0, abs_tol=0.01):
            raise ValueError("Ошибка нормировки признаков сцены")
        vectors.append(vector)
    return pack_vector(math.fsum(column) for column in zip(*vectors, strict=True))


def _extract(data: bytes, count: int) -> bytes | None:
    try:
        with as_file(files(__package__).joinpath("scene.swift")) as script:
            result = subprocess.run(
                ["/usr/bin/swift", str(script)],
                input=data,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                check=True,
                timeout=5 if count == 1 else 180,
            )
        return _mean(result.stdout, count)
    except (OSError, ValueError, subprocess.SubprocessError):
        # При недоступности Vision остаются обязательные признаки RGB и подписи.
        return None


def preview_vector(jpeg: bytes) -> bytes | None:
    return _extract(b64encode(jpeg) + b"\n", 1) if available() else None


def scene_vector(frames: tuple[Path, ...]) -> bytes | None:
    if len(frames) != FRAME_COUNT or not available():
        return None
    try:
        data = b"".join(b64encode(frame.read_bytes()) + b"\n" for frame in frames)
    except OSError:
        return None
    return _extract(data, FRAME_COUNT)
