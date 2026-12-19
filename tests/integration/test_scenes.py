"""Личный выбор и дополнительные векторы на временной базе, без сети и Vision."""

import json
import os
from math import sqrt
from unittest.mock import Mock, patch

from reels.adapters.sqlite.judge import Stale, load_candidate, targets
from reels.adapters.sqlite.media import save_scene
from reels.adapters.sqlite.preferences import (
    candidate_guide,
    configure,
    current_version,
    english_examples,
    preferences_status,
    prepare_scenes,
    select_batch,
)
from reels.application.judge import MODEL
from reels.application.media import SCENE_VECTOR_SIZE, Transcript, pack_vector
from reels.domain.preferences import InteractionGuide
from reels.runtime.bot import Settings
from reels.runtime.media import run_jobs
from reels.runtime.preferences import preferences

from .test_preferences import PreferenceFixture


def scene(x: float) -> bytes:
    return pack_vector([x, sqrt(1 - x**2)] + [0.0] * (SCENE_VECTOR_SIZE - 2))


class SceneTests(PreferenceFixture):
    def test_english_focus_does_not_queue_unchecked_cold_start(self) -> None:
        self.add("New")
        configure(self.db, self.owner, focus="english-interaction")
        self.assertEqual(self.select()["review"], 0)
        self.assertIsNone(self.feedback.current("New"))
        self.assertEqual(self.speech_count(), 0)
        self.add("Good")
        self.rate("Good", "yes")
        self.assertEqual(self.select()["select"], 1)
        self.assertEqual(self.speech_count(), 1)
        self.assertIsNone(self.feedback.current("New"))

    def test_english_focus_is_scoped_and_survives_new_feedback(self) -> None:
        self.add("Good")
        self.rate("Good", "yes")
        first = configure(self.db, self.owner, focus="interaction")
        self.assertIsNone(english_examples(self.db, self.owner))
        version = configure(self.db, self.owner, focus="english-interaction")
        self.assertNotEqual(first, version)
        self.assertEqual(configure(self.db, self.owner), version)
        self.assertIsNone(english_examples(self.db, self.owner + 1))
        self.add("Second")
        self.rate("Second", "yes")
        self.assertIsNone(current_version(self.db, self.owner))
        self.assertEqual(len(english_examples(self.db, self.owner) or []), 2)
        self.assertNotEqual(self.select()["version"], version)
        status = preferences_status(self.db, self.owner, 1)
        self.assertEqual(status["focus"], "english-interaction")
        configure(self.db, self.owner, focus="interaction")
        self.assertIsNone(english_examples(self.db, self.owner))

    def test_strongest_scene_uses_limited_judge_calls_first(self) -> None:
        for i in range(3):
            save_scene(self.db, self.add(f"Positive{i}"), scene(1))
            self.rate(f"Positive{i}", "yes")
            save_scene(self.db, self.add(f"Negative{i}"), scene(0))
            self.rate(f"Negative{i}", "no", "style")
        save_scene(self.db, self.add("Earlier"), scene(0.8))
        save_scene(self.db, self.add("Closer"), scene(0.95))
        save_scene(self.db, self.add("Same"), scene(0.95))
        version = self.select()["version"]
        run_jobs(
            self.queue, self.store.folder, "speech", 3, speech=lambda clip: Transcript("silence")
        )
        self.assertEqual(
            targets(self.queue, self.owner, None), [(version, 8), (version, 9), (version, 7)]
        )
        self.assertEqual(targets(self.queue, self.owner, 7), [(version, 7)])

    def test_owner_exclusion_outlives_capture_and_rating_changes(self) -> None:
        self.rate("Later", "yes")
        self.feedback.add("Later", "example", "Личный диалог")
        self.rate("Later", "yes", owner=8)
        item = self.db.execute(
            "SELECT id FROM feedback_items WHERE recipient_id = ?", (self.owner,)
        ).fetchone()[0]
        with self.assertRaises(ValueError):
            configure(self.db, 8, exclude=item)
        version = configure(self.db, self.owner, focus="interaction", exclude=item)
        self.assertEqual(preferences_status(self.db, self.owner, 3)["excluded"], 1)
        self.assertEqual(self.select()["unavailable"], 0)
        self.add("Later")
        self.feedback.add("Later", "example", "Другое пояснение")
        self.rate("Later", "no", "style")
        self.assertEqual(self.select()["version"], version)
        self.assertEqual(self.select()["negative"], 0)
        self.assertEqual(
            candidate_guide(self.db, self.owner, version), InteractionGuide(0, 0, 0, 0)
        )
        self.assertIsNone(candidate_guide(self.db, 8, version))
        self.assertEqual(select_batch(self.queue, 8, 10)["positive"], 1)
        self.assertEqual(preferences_status(self.db, 8, 3)["focus"], "examples")
        events = self.db.execute("SELECT * FROM feedback_events").fetchall()
        restored = configure(self.db, self.owner, include=item)
        self.assertNotEqual(restored, version)
        self.assertEqual(self.select()["negative"], 1)
        self.assertEqual(self.db.execute("SELECT * FROM feedback_events").fetchall(), events)
        self.assertEqual(self.speech_count(), 0)

    def test_scene_backfill_skips_seen_and_corrupt_files_and_retries(self) -> None:
        for code in ("One", "Two", "Three"):
            self.add(code)
            self.rate(code, "yes")
        folder = self.store.folder
        compute = Mock(return_value=scene(1))
        version = self.select()["version"]
        report = prepare_scenes(self.db, self.owner, folder, 1, compute)
        self.assertEqual(report, {"prepared": 1, "failed": 0, "missing": 0})
        self.assertEqual(len(compute.call_args.args[0]), 6)
        self.assertIsNone(current_version(self.db, self.owner))
        self.assertNotEqual(self.select()["version"], version)
        key = self.db.execute("SELECT id FROM captures WHERE reel_code='Two'").fetchone()[0]
        path = folder / key / "3.jpg"
        original = path.read_bytes()
        path.write_bytes(b"bad")
        self.db.execute(
            "UPDATE media_features SET files_state='deleted' WHERE capture_id IN "
            "(SELECT id FROM captures WHERE reel_code='Three')"
        )
        report = prepare_scenes(self.db, self.owner, folder, 10, compute)
        self.assertEqual(report, {"prepared": 0, "failed": 1, "missing": 1})
        compute.assert_called_once()
        path.write_bytes(original)
        self.assertEqual(prepare_scenes(self.db, self.owner, folder, 10, compute)["prepared"], 1)
        self.db.execute("UPDATE scene_features SET vector=x'00' WHERE capture_id=?", (key,))
        self.assertEqual(self.select()["scenes"], 1)
        self.assertEqual(self.select()["positive"], 3)
        self.assertEqual(prepare_scenes(self.db, self.owner, folder, 10, compute)["prepared"], 1)
        self.assertEqual(self.speech_count(), 0)

    def test_scene_votes_and_versioned_guide_reach_only_the_current_candidate(self) -> None:
        notes = ("Беседа", "Личный диалог", "Взаимодействие и флирт")
        for i, note in enumerate(notes):
            code = f"Approved{i}"
            save_scene(self.db, self.add(code, 1), scene(0.9 - i * 0.1))
            self.feedback.add(code, "example", note)
            self.rate(code, "yes")
            other = f"Declined{i}"
            save_scene(self.db, self.add(other), scene(0.75))
            self.feedback.add(other, "example", "Диалог и флирт")
            self.rate(other, "no", "plot")
        save_scene(self.db, self.add("New"), scene(1))
        version = configure(self.db, self.owner, focus="interaction")
        self.assertEqual(self.select()["select"], 1)
        self.assertEqual(self.select()["select"], 0)
        status = preferences_status(self.db, self.owner, 2)
        self.assertEqual(status["scenes"], 6)
        self.assertNotIn("Личный", json.dumps(status, ensure_ascii=False))
        row = self.db.execute("SELECT * FROM preference_decisions").fetchone()
        self.assertEqual((row["positive_score"], row["negative_score"]), (0.9, 0.75))
        self.assertEqual((row["scene_positive"], row["scene_negative"]), (0.8, 0.75))
        run_jobs(
            self.queue, self.store.folder, "speech", 1, speech=lambda clip: Transcript("no_speech")
        )
        spec, candidate = load_candidate(self.db, self.owner, version, 7, MODEL)
        self.assertEqual(candidate.guide, InteractionGuide(3, 2, 1, 1))
        self.assertEqual(candidate.examples[0]["note"], notes[0])
        self.assertNotIn(notes[1], candidate.payload())
        self.assertNotIn(notes[0], spec.encoded_inputs())
        self.feedback.add("Approved1", "example", "Новый комментарий")
        with self.assertRaises(Stale):
            load_candidate(self.db, self.owner, version, 7, MODEL)
        second = self.select()["version"]
        self.assertNotEqual(second, version)
        self.assertEqual(candidate_guide(self.db, self.owner, second), InteractionGuide(3, 1, 1, 1))
        self.assertEqual(self.speech_count(), 1)
        third = configure(self.db, self.owner, focus="examples")
        self.assertNotEqual(second, third)
        self.assertIsNone(candidate_guide(self.db, self.owner, third))

    def test_configure_and_backfill_do_not_send_or_select(self) -> None:
        self.add("Good")
        self.rate("Good", "yes")
        self.add("New")
        Settings("fake", self.owner, "test").save(self.home / "telegram.json")
        with (
            patch.dict(os.environ, {"REELS_HOME": str(self.home)}),
            patch("reels.adapters.media.scene.available", return_value=True),
            patch("reels.adapters.media.scene.scene_vector", return_value=scene(1)),
        ):
            preferences("configure", trial="test", focus="interaction")
            self.assertEqual(preferences("scenes", trial="test")["prepared"], 1)
            result = preferences("status", trial="test")
            self.assertEqual(result["focus"], "interaction")
            self.assertIsNone(result["version"])
            self.assertEqual(result["scenes"], 1)
            self.assertEqual(result["items"], [])
        self.assertEqual(self.speech_count(), 0)
        self.assertIsNone(self.db.execute("SELECT * FROM deliveries").fetchone())
        self.assertIsNone(self.db.execute("SELECT * FROM judge_calls").fetchone())
