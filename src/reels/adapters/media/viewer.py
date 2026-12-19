"""Индекс для перемотки записей MediaRecorder. Исходные файлы не меняются."""

from functools import lru_cache
from io import BytesIO
from pathlib import Path

import av

from reels.adapters.media.telegram import mp4
from reels.application.media import InvalidCapture


@lru_cache(maxsize=3)
def playable(source: Path, checksum: str, as_mp4: bool) -> bytes:
    # Контрольная сумма входит в ключ. До обращения к кэшу проверяем файл и его реестр.
    if as_mp4:
        return mp4(source)
    target = BytesIO()
    try:
        with (
            av.open(source, format="webm") as clip,
            av.open(target, mode="w", format="webm") as output,
        ):
            if len(clip.streams.video) != 1 or len(clip.streams.audio) > 1:
                raise InvalidCapture
            streams = {
                stream.index: output.add_stream_from_template(stream)
                for stream in clip.streams
                if stream.type in ("video", "audio")
            }
            for packet in clip.demux():
                if packet.size and packet.stream is not None and packet.stream.index in streams:
                    packet.stream = streams[packet.stream.index]
                    output.mux(packet)
    except (av.FFmpegError, OSError, ValueError, OverflowError) as exc:
        raise InvalidCapture from exc
    return target.getvalue()


@lru_cache(maxsize=128)
def cover(source: Path, checksum: str) -> bytes:
    """В первых сохранённых JPEG видны кнопки ленты. Для обложки берём само видео."""
    try:
        with av.open(source, format="webm") as clip:
            if len(clip.streams.video) != 1:
                raise InvalidCapture
            stream = clip.streams.video[0]
            stream.codec_context.thread_count = 1
            if not (
                0 < stream.codec_context.width <= 960 and 0 < stream.codec_context.height <= 960
            ):
                raise InvalidCapture
            # Пропускаем первые кадры переключения плеера, не декодируя весь фрагмент.
            for index, frame in enumerate(clip.decode(video=0)):
                if index >= 6 or (frame.time or 0) >= 0.4:
                    break
            else:
                raise InvalidCapture
            image = frame.to_image()
            image.thumbnail((520, 860))
            output = BytesIO()
            image.save(output, format="JPEG", quality=86)
            return output.getvalue()
    except (av.FFmpegError, OSError, ValueError, OverflowError) as exc:
        raise InvalidCapture from exc
