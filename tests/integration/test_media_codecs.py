"""Настоящие JPEG и WebM создаются в памяти. Веса и сеть для этих тестов не нужны."""

import json
import math
import os
import unittest
from collections.abc import Iterator
from dataclasses import replace
from fractions import Fraction
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.database import open_database, read_database
from reels.application.collector import Limits, MediaFile
from reels.application.media import (
    InvalidCapture,
    RecognitionError,
    Segment,
    TimedFile,
    Transcript,
    unpack_vector,
)
from reels.private import make_private
from reels.runtime.media import media

from .test_collector import example

_ENABLED = all(find_spec(name) for name in ("av", "faster_whisper", "PIL", "numpy"))


def webm(*, audio: bool, jitter: bool = False) -> bytes:
    import av
    import numpy as np

    data = BytesIO()
    with av.open(data, mode="w", format="webm") as mux:
        video = mux.add_stream("libvpx", rate=10)
        video.codec_context.width = video.codec_context.height = 32
        video.codec_context.pix_fmt = "yuv420p"
        sound = mux.add_stream("libopus", rate=48000) if audio else None
        if sound:
            sound.codec_context.layout = "mono"
            if jitter:
                sound.codec_context.options = {"frame_duration": "60"}
        index = 0

        def write_audio(packets: "list[av.Packet[av.AudioStream]]") -> None:
            nonlocal index
            for packet in packets:
                if jitter:
                    # Имитируем задержку старта и перекрытие соседних пакетов Chromium.
                    ms = 81 + index * 60 - (23 if index % 2 else 0)
                    packet.pts = packet.dts = ms * 48
                    index += 1
                mux.mux(packet)

        for i in range(10):
            pixels = np.full((32, 32, 3), 20 * i, dtype=np.uint8)
            frame = av.VideoFrame.from_ndarray(pixels, format="rgb24")
            frame.pts = i
            mux.mux(video.encode(frame))
            if sound:
                silence = av.AudioFrame.from_ndarray(
                    np.zeros((1, 4800), dtype=np.int16), format="s16", layout="mono"
                )
                silence.sample_rate = 48_000
                silence.pts = i * 4800
                silence.time_base = Fraction(1, 48_000)
                write_audio(sound.encode(silence))
        mux.mux(video.encode())
        if sound:
            write_audio(sound.encode())
    return data.getvalue()


def jpeg(color: str) -> bytes:
    from PIL import Image

    data = BytesIO()
    Image.new("RGB", (32, 64), color).save(data, format="JPEG")
    return data.getvalue()


@unittest.skipUnless(_ENABLED, "Установите extra media")
class CodecTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        make_private(self.root, directory=True)
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.root)}))

    def test_webm_and_jpeg_with_and_without_audio(self) -> None:
        from reels.adapters.media.speech import Speech

        with open_database(self.root / "reels.sqlite3") as db:
            store = CollectorStore(db, self.root, Limits())
            for name, audio in (("silent", True), ("missing", False)):
                frames = tuple(MediaFile(i, i * 100, jpeg("purple")) for i in range(1, 7))
                original = example(name, name)
                shot = replace(
                    original, files=(MediaFile(0, 0, webm(audio=audio)), *frames), has_audio=audio
                )
                store.save(name, shot)

        def run(action: str, show: int | None = None) -> dict[str, object]:
            return media(action, trial=None, limit=50, show=show, apply=False)

        with patch("reels.adapters.media.speech.WhisperModel") as model:
            self.assertIsNone(Speech().model)
            self.assertEqual(run("prepare")["prepared"], 2)
            self.assertEqual(run("speech", 1)["silence"], 1)
            self.assertEqual(run("speech", 2)["unavailable"], 1)
            model.assert_not_called()
        with read_database(self.root / "reels.sqlite3") as db:
            self.assertEqual(
                [r[0] for r in db.execute("SELECT video_frames FROM media_features")], [10, 10]
            )
            self.assertEqual(db.execute("SELECT count(*) FROM media_frames").fetchone()[0], 12)
            for record in db.execute("SELECT segments FROM transcripts"):
                self.assertEqual(json.loads(record[0]), [])

    def test_preferences_select_only_the_matching_recording_before_speech(self) -> None:
        from reels.adapters.sqlite.control import process_choice
        from reels.adapters.sqlite.feedback import Feedback
        from reels.application.feedback import Choice
        from reels.runtime.bot import Settings
        from reels.runtime.preferences import preferences

        Settings("fake", 7, None).save(self.root / "telegram.json")
        with open_database(self.root / "reels.sqlite3") as db:
            store = CollectorStore(db, self.root, Limits())
            clip = MediaFile(0, 0, webm(audio=True))
            for name, color in (("Good", "red"), ("Similar", "#fa0800"), ("Other", "blue")):
                frames = tuple(MediaFile(i, i * 100, jpeg(color)) for i in range(1, 7))
                original = example(name, name)
                store.save(name, replace(original, files=(clip, *frames)))
            feedback = Feedback(db, 7)
            feedback.add("Good", "example")
            card = feedback.card("Good")
            feedback.bind(card, 10, 123)
            process_choice(db, 10, 1, 7, 123, Choice(card.key, "yes"))

        def run(action: str) -> dict[str, object]:
            return media(action, trial=None, limit=50, show=None, apply=False)

        self.assertEqual(run("prepare")["prepared"], 3)
        self.assertEqual(run("speech"), {"mode": "media-speech"})
        result = preferences("select")
        self.assertEqual((result["select"], result["skip"]), (1, 1))
        self.assertEqual(run("speech")["silence"], 1)
        with read_database(self.root / "reels.sqlite3") as db:
            rows = db.execute("SELECT reel_code FROM jobs WHERE stage='speech'").fetchall()
            self.assertEqual([row[0] for row in rows], ["Similar"])

    def test_image_similarity_and_corrupt_media(self) -> None:
        from reels.adapters.media.features import frame_vector, inspect_clip

        path = self.root / "input"

        def vector(color: str) -> tuple[float, ...]:
            path.write_bytes(jpeg(color))
            return unpack_vector(frame_vector(path))

        red = vector("#ff0000")
        self.assertEqual(len(red), 304)
        self.assertGreater(math.sumprod(red, vector("#f00000")), math.sumprod(red, vector("blue")))
        for check in (inspect_clip, frame_vector):
            path.write_bytes(b"bad")
            with self.assertRaises(InvalidCapture):
                check(path)

    @unittest.skipUnless(find_spec("playwright"), "Установите extra probe")
    def test_english_feed_stops_before_browser_if_model_cannot_start(self) -> None:
        from reels.adapters.sqlite.preferences import configure
        from reels.application.collector import PreviewUnavailable
        from reels.application.media import ModelUnavailable
        from reels.runtime.bot import Settings
        from reels.runtime.collector import collect

        Settings("fake", 7, None).save(self.root / "telegram.json")
        with open_database(self.root / "reels.sqlite3") as db:
            configure(db, 7, focus="english-interaction")
        with (
            patch("reels.adapters.media.preview.load_model") as load,
            patch("reels.runtime.collector.instagram") as source,
        ):
            load.side_effect = ModelUnavailable
            with self.assertRaises(ModelUnavailable):
                collect(self.root, 1)
            load.side_effect = RuntimeError("ошибка чтения весов")
            with self.assertRaises(PreviewUnavailable):
                collect(self.root, 1)
            source.assert_not_called()
        with read_database(self.root / "reels.sqlite3") as db:
            self.assertIsNone(db.execute("SELECT 1 FROM shows").fetchone())

    def test_english_preview_requires_recognizable_words_and_uses_memory(self) -> None:
        import numpy as np

        from reels.adapters.media.preview import EnglishPreview
        from reels.application.collector import CollectionPaused

        with patch("reels.adapters.media.preview.load_model") as load:
            preview = EnglishPreview([])
        self.assertTrue(preview.scene(b""))
        self.assertEqual(preview.speech(webm(audio=False)), "unclear")
        self.assertEqual(preview.speech(webm(audio=True)), "unclear")
        model = load.return_value
        model.transcribe.assert_not_called()
        with patch("reels.adapters.media.preview.decode_audio") as decode:
            decode.return_value = (0, np.ones(16000))
            for language, confidence, text, expected in (
                ("es", 0.94, "How are you?", "other"),
                ("fr", 0.33, "How are you?", "unclear"),
                ("en", 0.99, "Thank you.", "unclear"),
                ("en", 0.88, "Where did you go?", "english"),
            ):
                model.transcribe.return_value = (
                    iter([SimpleNamespace(text=text)]),
                    SimpleNamespace(language=language, language_probability=confidence),
                )
                self.assertEqual(preview.speech(b"audio"), expected)
                self.assertIsInstance(decode.call_args.args[0], BytesIO)
            model.transcribe.side_effect = RuntimeError("сбой модели")
            with self.assertRaises(CollectionPaused):
                preview.speech(b"data")

    def test_foreign_language_checks_spoken_words_and_reuses_only_the_latest_probe(self) -> None:
        import numpy as np

        from reels.adapters.media.preview import EnglishPreview

        with patch("reels.adapters.media.preview.load_model") as load:
            preview = EnglishPreview([])
        model = load.return_value
        decode = self.enterContext(patch("reels.adapters.media.preview.decode_audio"))
        decode.return_value = (0, np.ones(48000))
        for index, (language, text) in enumerate(
            (
                ("es", "Hola amigo, ¿cómo estás?"),
                ("ru", "Скажи, где мы сегодня встретимся?"),
                ("zh", "你今天晚上打算去哪儿？"),
            ),
            1,
        ):
            with self.subTest(language=language):
                clip = f"probe-{index}".encode()
                model.transcribe.return_value = (
                    iter([self.foreign_segment(text)]),
                    SimpleNamespace(
                        language=language,
                        language_probability=0.90,
                        duration=3,
                        duration_after_vad=2,
                    ),
                )
                self.assertEqual(preview.speech(clip), "other")
                self.assertEqual(preview.foreign_language(clip), language)
                self.assertEqual(model.transcribe.call_count, index)
                self.assertTrue(model.transcribe.call_args.kwargs["vad_filter"])
        decode.return_value = (0, np.zeros(48000))
        self.assertIsNone(preview.foreign_language(b"different"))
        self.assertIsNone(preview.foreign_language(b"probe-3"))
        self.assertEqual(model.transcribe.call_count, 3)
        self.assertEqual(decode.call_count, 5)

    @staticmethod
    def foreign_segment(text: str = "Скажи, где мы сегодня встретимся?") -> SimpleNamespace:
        return SimpleNamespace(
            text=text,
            start=0.2,
            end=2.2,
            no_speech_prob=0.01,
            avg_logprob=-0.3,
            compression_ratio=1.1,
            temperature=0,
        )

    def test_foreign_language_withholds_uncertain_or_incomplete_recognition(self) -> None:
        import numpy as np

        from reels.adapters.media.preview import EnglishPreview

        with patch("reels.adapters.media.preview.load_model") as load:
            preview = EnglishPreview([])
        model = load.return_value
        info = SimpleNamespace(
            language="ru", language_probability=0.98, duration=3, duration_after_vad=2
        )
        decode = self.enterContext(patch("reels.adapters.media.preview.decode_audio"))
        decode.return_value = (0, np.ones(48000))
        for key, value in (
            ("language_probability", 0.899),
            ("language_probability", float("nan")),
            ("language", "en"),
            ("language", "zh"),
            ("duration_after_vad", 0.15),
            ("no_speech_prob", 0.8),
            ("avg_logprob", -1.5),
            ("compression_ratio", 4.0),
            ("temperature", 0.8),
            ("end", 0.22),
            ("text", "Where are you going today?"),
            ("text", "Simple phrase without obvious markers"),
            ("text", "Спасибо за просмотр!"),
            ("text", "Привет"),
            ("text", "Да да да да да"),
            ("text", "Раз два три раз два три"),
            ("text", "[играет спокойная музыка]"),
        ):
            with self.subTest(key=key, value=value):
                part = self.foreign_segment()
                metadata = SimpleNamespace(**vars(info))
                setattr(metadata if hasattr(metadata, key) else part, key, value)
                model.transcribe.return_value = (iter([part]), metadata)
                preview.speech(b"probe")
                self.assertIsNone(preview.foreign_language(b"probe"))

        def partial() -> Iterator[SimpleNamespace]:
            yield self.foreign_segment()
            raise RuntimeError("сбой декодера")

        for segments in (iter([]), partial()):
            model.transcribe.return_value = (segments, info)
            self.assertEqual(preview.speech(b"partial"), "other")
            self.assertIsNone(preview.foreign_language(b"partial"))

    def test_local_time_offset_silence_no_speech_and_late_error(self) -> None:
        import numpy as np

        from reels.adapters.media.speech import Speech

        clip = TimedFile(0, 427, self.root / "unused")
        speech = Speech()
        model = Mock()
        speech.model = model
        first = SimpleNamespace(text=" привет ", start=0.1, end=0.96)
        tail = SimpleNamespace(text="привет", start=0.96, end=1.02)

        def partial() -> Iterator[SimpleNamespace]:
            yield first
            raise RuntimeError("сбой декодера")

        with patch("reels.adapters.media.speech.decode_audio") as decode:
            decode.return_value = 81, np.zeros(16000)
            self.assertEqual(speech(clip), Transcript("silence"))
            model.transcribe.assert_not_called()
            decode.return_value = 81, np.ones(16000)
            model.transcribe.return_value = (iter([]), None)
            self.assertEqual(speech(clip), Transcript("no_speech"))
            model.transcribe.return_value = (iter([first, tail]), None)
            self.assertEqual(speech(clip), Transcript("speech", (Segment(608, 1468, "привет"),)))
            model.transcribe.return_value = (partial(), None)
            with self.assertRaises(RecognitionError):
                speech(clip)
            model.transcribe.return_value = (
                iter([SimpleNamespace(text="нет", start=1.2, end=2)]),
                None,
            )
            with self.assertRaises(RecognitionError):
                speech(clip)
