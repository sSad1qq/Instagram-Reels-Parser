"""Превращаем сохранённый WebM в пригодный для просмотра в чате MP4."""

from fractions import Fraction
from pathlib import Path
from tempfile import TemporaryDirectory

import av

from reels.application.media import InvalidCapture

_MAX_BYTES = 49_000_000  # Запас перед ограничением Bot API в 50 МБ.


def mp4(source: Path) -> bytes:
    # Для faststart мультиплексор повторно открывает файл и переносит индекс в начало.
    with TemporaryDirectory(prefix="reels-video-") as work:
        path = Path(work) / "reel.mp4"
        try:
            with (
                av.open(source, format="webm") as clip,
                av.open(path, "w", format="mp4", options={"movflags": "+faststart"}) as output,
            ):
                if len(clip.streams.video) != 1 or len(clip.streams.audio) > 1:
                    raise InvalidCapture
                original = clip.streams.video[0].codec_context
                if any(n <= 0 or n % 2 or n > 960 for n in (original.width, original.height)):
                    raise InvalidCapture
                video = output.add_stream("libx264", rate=15)
                video.options = {"preset": "veryfast", "crf": "23"}
                codec = video.codec_context
                codec.width, codec.height = original.width, original.height
                codec.pix_fmt = "yuv420p"
                codec.thread_count = 2
                # В записи браузера частота переменная. Сохраняем исходную шкалу обеих дорожек.
                codec.time_base = Fraction(1, 1000)
                audio = output.add_stream("aac", rate=48000) if clip.streams.audio else None
                if audio:
                    audio.codec_context.layout = "stereo"
                    audio.codec_context.bit_rate = 96_000
                frames = samples = 0
                next_sample = 0
                for frame in clip.decode():
                    if frame.is_corrupt or frame.time is None or not -1 <= frame.time <= 95:
                        raise InvalidCapture
                    if isinstance(frame, av.VideoFrame):
                        frames += 1
                        if frames > 6000 or (frame.width, frame.height) != (
                            codec.width,
                            codec.height,
                        ):
                            raise InvalidCapture
                        output.mux(video.encode(frame))
                    elif audio and isinstance(frame, av.AudioFrame):
                        if frame.sample_rate != 48000:
                            raise InvalidCapture
                        # У Opus из Chromium соседние 60 мс звука могут идти через 37 мс.
                        # Оставляем смещение начала и большие паузы, убираем дрожание меток.
                        start = round(frame.time * 48000)
                        if not samples or start - next_sample > 4800:
                            next_sample = start
                        frame.time_base = Fraction(1, 48000)
                        frame.pts = next_sample
                        next_sample += frame.samples
                        samples += frame.samples
                        if samples > 95 * 48000:
                            raise InvalidCapture
                        output.mux(audio.encode(frame))
                if not frames:
                    raise InvalidCapture
                output.mux(video.encode())
                if audio:
                    output.mux(audio.encode())
        except (av.FFmpegError, OSError, ValueError, OverflowError) as exc:
            raise InvalidCapture from exc
        if not 0 < path.stat().st_size <= _MAX_BYTES:
            raise InvalidCapture
        return path.read_bytes()
