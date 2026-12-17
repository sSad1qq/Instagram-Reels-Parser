"""Локальная расшифровка. Дорожка существует только в памяти этого процесса."""

from pathlib import Path

import av
import numpy as np
from faster_whisper import WhisperModel  # type: ignore[import-untyped]
from numpy.typing import NDArray

from reels.application.media import (
    InvalidCapture,
    ModelUnavailable,
    RecognitionError,
    Segment,
    TimedFile,
    Transcript,
)

_REVISION = "536b0662742c02347bc0e980a01041f333bce120"
_RATE = 16_000
_MAX_SAMPLES = 95 * _RATE  # Сборщик пишет до 90 с, оставляем запас на завершение записи.


def model_path(*, download: bool = False) -> Path:
    from faster_whisper.utils import download_model  # type: ignore[import-untyped]

    try:
        path = Path(
            download_model(
                "small", revision=_REVISION, local_files_only=not download, use_auth_token=False
            )
        )
        # При отсутствии tokenizer.json библиотека может отдельно запросить его в сети.
        for name in ("config.json", "model.bin", "tokenizer.json", "vocabulary.txt"):
            if not (path / name).is_file():
                raise FileNotFoundError
        return path
    except Exception as exc:
        if download:
            raise ValueError("Не удалось загрузить модель small. Проверьте подключение") from exc
        raise ModelUnavailable("Сначала выполните reels media download") from exc


def decode_audio(path: Path) -> tuple[int, NDArray[np.float32]]:
    """Моно 16 кГц. Пропуски на шкале записи заполняем нулями, без сжатия времени."""
    signal = np.zeros(_MAX_SAMPLES, dtype=np.float32)
    first = _MAX_SAMPLES
    end = 0
    resampler = av.AudioResampler(format="flt", layout="mono", rate=_RATE)

    def append(frame: av.AudioFrame) -> None:
        nonlocal first, end
        start = round(frame.time * _RATE) if frame.time is not None else end
        data = frame.to_ndarray().ravel()
        if start < 0:
            data = data[-start:]
            start = 0
        if start + len(data) > _MAX_SAMPLES or frame.is_corrupt:
            raise InvalidCapture
        if not len(data):
            return
        first = min(first, start)
        signal[start : start + len(data)] = data
        end = max(end, start + len(data))

    try:
        with av.open(path, format="webm") as container:
            if len(container.streams.audio) != 1:
                raise InvalidCapture
            for frame in container.decode(audio=0):
                for output in resampler.resample(frame):
                    append(output)
            for output in resampler.resample(None):
                append(output)
    except (av.FFmpegError, OSError, ValueError) as exc:
        raise InvalidCapture from exc
    if not end or not np.isfinite(signal[:end]).all():
        raise InvalidCapture
    return round(first * 1000 / _RATE), signal[first:end]


class Speech:
    """Загружаем одну модель только при первом непустом сигнале в партии."""

    def __init__(self) -> None:
        self.model: WhisperModel | None = None

    def __call__(self, clip: TimedFile) -> Transcript:
        offset, signal = decode_audio(clip.path)
        origin = clip.time_ms + offset
        if np.max(np.abs(signal)) < 1 / 32768:
            return Transcript("silence")
        try:
            if self.model is None:
                self.model = WhisperModel(
                    str(model_path()),
                    device="cpu",
                    compute_type="int8",
                    cpu_threads=3,
                    local_files_only=True,
                )
            segments, _ = self.model.transcribe(
                signal,
                vad_filter=True,
                beam_size=3,
                word_timestamps=True,
                condition_on_previous_text=False,
            )
            duration = round(len(signal) * 1000 / _RATE)
            result: list[Segment] = []
            for item in segments:
                text = item.text.strip()
                if not text:
                    continue
                start = round(item.start * 1000)
                end = min(duration, round(item.end * 1000))
                # На границе записи Whisper может повторить целую фразу за несколько
                # десятков миллисекунд, выдав нулевую длительность почти всем словам.
                if (
                    result
                    and text == result[-1].text
                    and end - start < 100
                    and duration - end < 100
                ):
                    continue
                if not 0 <= start < end or (result and origin + start < result[-1].start_ms):
                    raise RecognitionError
                result.append(Segment(origin + start, origin + end, text))
            if not result:
                return Transcript("no_speech")
            return Transcript("speech", tuple(result))
        except ModelUnavailable:
            raise
        except Exception as exc:
            # Итератор декодирует лениво. Частичная расшифровка не попадёт в БД.
            raise RecognitionError from exc
