"""Два синтетических WebM проходят через штатные процессы без внешних сервисов."""

import unittest
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path
from unittest.mock import patch

from reels.adapters.telegram.api import Telegram
from reels.application.collector import Capture, MediaFile
from reels.runtime.bot import Settings
from reels.runtime.config import Config, Location, Permissions
from reels.runtime.scheduler import tick
from reels.runtime.supervisor import worker_loop

from .test_collector import example
from .test_judge import answer
from .test_media_codecs import jpeg, webm
from .test_preferences import PreferenceFixture

_ENABLED = all(find_spec(name) for name in ("av", "faster_whisper", "PIL", "numpy", "playwright"))


@unittest.skipUnless(_ENABLED, "Установите extra media и probe")
class RuntimeCodecTests(PreferenceFixture):
    def test_from_scheduled_session_to_card_with_real_codecs_and_no_network(self) -> None:
        location = Location(self.home, "test")
        location.initialize()
        location.config.write_text(
            'collection_enabled=true\ncollect_at=["10:00"]\nsession_size=2\n'
            'media_enabled=true\njudging_enabled=true\ndaily_calls=1\ndigest_at="23:30"'
        )
        cfg = Config.load(location.config)
        flags = Permissions(collect=True, use_codex=True)
        Settings("fake", self.owner, "test").save(self.home / "telegram.json")
        self.rate("Example", "yes")
        before = datetime(2026, 12, 18, 19, 0, tzinfo=UTC)

        def fake_source(root: Path, session: str, **kwargs: object) -> Iterator[Capture]:
            clip = MediaFile(0, 0, webm(audio=True))
            for index, (code, color) in enumerate((("Example", "red"), ("New", "#ff6600")), 1):
                content = example(session, code)
                sample = content.sample
                assert sample.observation
                obs = replace(sample.observation, position=index)
                frames = tuple(MediaFile(i, 100 * i, jpeg(color)) for i in range(1, 7))
                yield replace(
                    content,
                    sample=replace(sample, position=index, observation=obs),
                    files=(clip, *frames),
                )

        def step(name: str) -> str:
            return worker_loop(name, location, flags, "test", once=True)

        with (
            patch(
                "reels.adapters.instagram.collector.instagram", side_effect=fake_source
            ) as source,
            patch("reels.runtime.workers.Codex") as client,
            patch.object(Telegram, "_post", side_effect=AssertionError("Telegram")),
            patch("reels.adapters.media.speech.WhisperModel") as model,
        ):
            client.return_value.evaluate.return_value = answer(quotes=[])
            tick(location, cfg, flags, "test", now=before)
            self.assertEqual(step("collector"), "completed")
            self.assertEqual(step("collector"), "idle")
            source.assert_called_once()
            self.assertEqual(step("media"), "processed")
            self.assertEqual(step("media"), "processed")
            self.assertEqual(
                self.db.execute("SELECT status FROM transcripts").fetchone()[0], "silence"
            )
            model.assert_not_called()
            self.assertEqual(step("judge"), "processed")
            self.assertEqual(step("judge"), "daily_limit")
            client.return_value.evaluate.assert_called_once()
            for hours in (3, 5):
                tick(location, cfg, flags, "test", now=before + timedelta(hours=hours))
            self.assertEqual(step("sender"), "disabled")
        self.assertEqual(
            [tuple(r) for r in self.db.execute("SELECT reel_code,state FROM deliveries")],
            [("New", "pending")],
        )
        self.assertEqual(self.db.execute("SELECT count(*) FROM delivery_attempts").fetchone()[0], 0)
