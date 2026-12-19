"""Полный путь оценки до задания speech на вымышленных показах без сети."""

import json
import os
import sqlite3
import struct
import subprocess
import sys
import unittest
from contextlib import closing
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.control import process_choice, process_request
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.media import save_features
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import candidate_examples, preferences_status, select_batch
from reels.application.collector import Limits
from reels.application.feedback import Choice, Request
from reels.application.media import Features, Transcript, caption_vector, pack_vector
from reels.domain.preferences import REVIEW_LIMIT, Decision, Example, Signature, evaluate
from reels.runtime.bot import Settings
from reels.runtime.config import Config
from reels.runtime.locks import process_lock
from reels.runtime.media import run_jobs
from reels.runtime.preferences import preferences
from reels.runtime.workers import process_media

from .test_collector import example


def frame(axis: int) -> bytes:
    return pack_vector(float(i == axis) for i in range(304))


class PreferenceFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.home / "trials" / "test"
        self.data.mkdir(parents=True)
        self.path = self.data / "reels.sqlite3"
        self.db = self.enterContext(open_database(self.path))
        self.queue = JobQueue(self.db)
        self.store = CollectorStore(self.db, self.data, Limits())
        self.owner = 7
        self.feedback = Feedback(self.db, self.owner)
        self.update = 0

    def add(self, code: str, axis: int = 0, *, caption: str | None = None) -> str:
        self.store.save(code, example(code, code))
        lease = self.queue.claim("media", lease_seconds=60)
        assert lease and lease.spec.reel_code == code
        if caption:
            self.db.execute("UPDATE shows SET caption = ? WHERE reel_code = ?", (caption, code))
        features = Features(
            dict.fromkeys(range(1, 7), frame(axis)), caption_vector(caption), 1, True
        )
        save_features(self.queue, lease, features)
        return lease.spec.inputs["capture"]

    def rate(self, code: str, rating: str, reason: str | None = None, *, owner: int = 7) -> None:
        feedback = Feedback(self.db, owner)
        if feedback.current(code) is None:
            feedback.add(code, "example")
        card = feedback.card(code)
        self.update += 1
        message = self.update
        feedback.bind(card, 23, message)
        answer = process_choice(self.db, 23, self.update, owner, message, Choice(card.key, rating))
        assert answer and answer.card
        if reason:
            self.update += 1
            choice = Choice(card.key, reason, answer.card.revision)
            process_choice(self.db, 23, self.update, owner, message, choice)

    def select(self, limit: int = 50, *, explore: bool = False) -> dict[str, int]:
        return select_batch(self.queue, self.owner, limit, explore=explore)

    def speech_count(self) -> int:
        return int(self.db.execute("SELECT count(*) FROM jobs WHERE stage='speech'").fetchone()[0])


class PreferencesTests(PreferenceFixture):
    def test_manual_mode_keeps_filling_review_without_speech_after_first_yes(self) -> None:
        for i in range(REVIEW_LIMIT + 1):
            self.add(f"Reel{i}")
        prepare, speech = Mock(), Mock()

        def step() -> str:
            return process_media(
                self.queue,
                self.data,
                self.owner,
                Config(manual_review=True),
                "test",
                prepare,
                speech,
            )

        self.assertEqual(step(), "processed")
        self.assertEqual(step(), "idle")
        self.rate("Reel0", "yes")
        self.assertEqual(step(), "processed")
        self.assertIsNotNone(self.feedback.current(f"Reel{REVIEW_LIMIT}"))
        self.assertEqual(self.speech_count(), 0)
        speech.assert_not_called()
        self.assertEqual(step(), "idle")

    def test_cold_start_uses_existing_review_and_does_not_send_or_repeat(self) -> None:
        for i in range(REVIEW_LIMIT + 2):
            self.add(f"Reel{i}")
        first = self.select()
        self.assertEqual(first["review"], REVIEW_LIMIT)
        self.assertEqual(self.select()["review"], 0)
        self.assertEqual(self.speech_count(), 0)
        self.assertIsNone(self.db.execute("SELECT * FROM deliveries").fetchone())
        response = process_request(self.db, 23, 100, self.owner, Request("reels"))
        assert response and response.card
        self.assertEqual(response.card.code, "Reel0")
        self.rate("Reel0", "unsure")
        next_run = self.select()
        self.assertEqual(next_run["review"], 1)
        self.assertEqual(next_run["version"], first["version"])
        self.assertEqual(next_run["negative"], 0)
        self.rate("Reel1", "yes")
        self.assertEqual(self.select()["select"], 1)
        self.assertEqual(self.speech_count(), 1)

    def test_views_seen_and_unsure_do_not_poison_a_similar_positive(self) -> None:
        for name in ("Yes", "Views", "Seen", "Unsure", "New"):
            self.add(name)
        self.rate("Yes", "yes")
        self.rate("Views", "no", "views")
        self.rate("Seen", "no", "seen")
        self.rate("Unsure", "unsure")
        result = self.select()
        self.assertEqual((result["positive"], result["negative"]), (1, 0))
        self.assertEqual(result["select"], 1)
        self.assertEqual(self.speech_count(), 1)
        self.assertEqual(self.select()["select"], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_events").fetchone()[0], 6)

    def test_correction_changes_decision_and_reuses_speech_after_restart(self) -> None:
        self.add("Good")
        self.add("Bad")
        self.add("New")
        self.rate("Good", "yes")
        self.rate("Bad", "no", "plot")
        first = self.select()
        self.assertEqual((first["skip"], first["select"]), (1, 0))
        self.assertEqual(self.speech_count(), 0)
        self.rate("Bad", "no", "views")
        self.assertIsNone(preferences_status(self.db, self.owner, 50)["version"])
        second = self.select()
        self.assertNotEqual(first["version"], second["version"])
        self.assertEqual((second["negative"], second["select"]), (0, 1))
        speech = Mock(return_value=Transcript("no_speech"))
        self.assertEqual(
            run_jobs(self.queue, self.store.folder, "speech", 10, speech=speech), {"no_speech": 1}
        )
        self.rate("Bad", "yes")
        self.store.save("repeat", example("repeat", "New"))
        with open_database(self.path) as db:
            queue = JobQueue(db)
            third = select_batch(queue, self.owner, 10)
            self.assertEqual(third["positive"], 2)
            self.assertEqual(third["select"], 1)
            self.assertEqual(select_batch(queue, self.owner, 10)["select"], 0)
            self.assertEqual(run_jobs(queue, self.store.folder, "speech", 10, speech=speech), {})
            self.assertEqual(
                db.execute("SELECT count(*) FROM preference_versions").fetchone()[0], 3
            )
            decisions = db.execute(
                "SELECT reason, speech_job_id FROM preference_decisions ORDER BY version_id"
            ).fetchall()
            self.assertEqual([r[0] for r in decisions], ["contrast", "similar", "similar"])
            self.assertEqual(decisions[1][1], decisions[2][1])
        self.assertEqual(self.speech_count(), 1)
        speech.assert_called_once()

    def test_context_is_scoped_current_and_distinct_from_public_status(self) -> None:
        self.add("Pos", caption="Личная подпись" * 30)
        self.add("Neg", 1)
        self.add("Next")
        self.feedback.add("Pos", "example", "Личная заметка")
        self.rate("Pos", "yes")
        self.rate("Neg", "no", "style")
        result = self.select()
        version = result["version"]
        context = candidate_examples(self.db, self.owner, version, 3)
        self.assertEqual([item["rating"] for item in context], ["yes", "no"])
        self.assertEqual(context[0]["note"], "Личная заметка")
        self.assertEqual(len(str(context[0]["caption"])), 200)
        self.assertEqual(context[1]["reason"], "style")
        status = json.dumps(preferences_status(self.db, self.owner, 10), ensure_ascii=False)
        for word in ("Личная", "Pos", "Neg", "Next"):
            self.assertNotIn(word, status)
        with self.assertRaises(ValueError):
            candidate_examples(self.db, 99, version, 3)
        self.feedback.add("Pos", "example", "Другая заметка")
        with self.assertRaises(ValueError):
            candidate_examples(self.db, self.owner, version, 3)
        updated = self.select()
        self.assertNotEqual(updated["version"], version)
        self.assertEqual(self.speech_count(), 1)
        saved = self.db.execute("SELECT note FROM preference_examples WHERE note IS NOT NULL")
        self.assertEqual([r[0] for r in saved], ["Личная заметка", "Другая заметка"])
        self.feedback.request_review(3)
        with self.assertRaises(ValueError):
            candidate_examples(self.db, self.owner, updated["version"], 3)

    def test_owner_case_and_existing_delivery_are_isolated(self) -> None:
        self.add("Case")
        self.add("case")
        self.add("Pending")
        self.rate("Case", "yes")
        self.rate("Case", "no", "style", owner=8)
        Outbox(self.db, self.owner).enqueue(3, "Одобрено вручную")
        first = self.select()
        self.assertEqual((first["positive"], first["negative"], first["select"]), (1, 0, 1))
        self.assertEqual(
            self.db.execute("SELECT reel_code FROM jobs WHERE stage='speech'").fetchone()[0],
            "case",
        )
        other = select_batch(self.queue, 8, 50)
        self.assertEqual((other["positive"], other["negative"], other["review"]), (0, 1, 2))
        self.assertNotEqual(first["version"], other["version"])
        self.assertEqual(self.select()["version"], first["version"])
        self.assertEqual(self.speech_count(), 1)

    def test_link_needs_capture_and_complete_compatible_features(self) -> None:
        self.rate("Waiting", "yes")
        first = self.select()
        self.assertEqual((first["positive"], first["unavailable"]), (0, 1))
        self.assertIsNone(self.db.execute("SELECT * FROM jobs").fetchone())
        self.store.save("Waiting", example("Waiting", "Waiting"))
        self.assertEqual(self.select(), first)
        lease = self.queue.claim("media", lease_seconds=60)
        assert lease
        save_features(
            self.queue, lease, Features(dict.fromkeys(range(1, 7), frame(0)), None, 1, True)
        )
        ready = self.select()
        self.assertEqual((ready["positive"], ready["unavailable"]), (1, 0))
        self.assertNotEqual(ready["version"], first["version"])
        self.db.execute("UPDATE media_features SET version = 'unknown'")
        self.assertEqual(self.select()["unavailable"], 1)

    def test_cleanup_keeps_example_but_cannot_select_missing_originals(self) -> None:
        good = self.add("Good")
        old = self.add("Removed")
        busy = self.add("Busy")
        self.add("Fresh")
        self.rate("Good", "yes")
        self.db.execute(
            "UPDATE media_features SET files_state='deleted' WHERE capture_id IN (?,?)",
            (good, old),
        )
        self.db.execute(
            "UPDATE media_features SET files_state='deleting' WHERE capture_id=?", (busy,)
        )
        result = self.select(limit=1)
        self.assertEqual((result["positive"], result["select"]), (1, 1))
        self.assertEqual(
            self.db.execute("SELECT reel_code FROM jobs WHERE stage='speech'").fetchone()[0],
            "Fresh",
        )
        self.assertEqual(self.select()["select"], 0)

    def test_corrupt_rows_are_not_examples_or_candidates_and_do_not_block_limit(self) -> None:
        self.add("Yes")
        self.rate("Yes", "yes")
        bad = self.add("Bad")
        self.rate("Bad", "no")
        self.db.execute("DELETE FROM media_frames WHERE number=2 AND capture_id=?", (bad,))
        for i, vector in enumerate(
            (b"bad", bytes(1216), struct.pack("<304f", *[float("nan")] * 304))
        ):
            key = self.add(f"Broken{i}")
            self.db.execute(
                "UPDATE media_frames SET vector=? WHERE capture_id=? AND number=3", (vector, key)
            )
        self.add("Valid")
        result = self.select(limit=1)
        self.assertEqual((result["negative"], result["unavailable"]), (0, 1))
        self.assertEqual((result["invalid"], result["select"]), (3, 1))
        self.assertEqual(self.speech_count(), 1)

    def test_comparison_uses_time_then_number(self) -> None:
        first = self.add("A")
        second = self.add("B")
        self.rate("A", "yes")
        for key, order in ((first, (4, 1, 2, 6, 3, 5)), (second, (1, 2, 3, 4, 5, 6))):
            for axis, number in enumerate(order):
                self.db.execute(
                    "UPDATE artifacts SET time_ms=? WHERE capture_id=? AND number=?",
                    (1 if axis == 2 else axis, key, number),
                )
                self.db.execute(
                    "UPDATE media_frames SET vector=? WHERE capture_id=? AND number=?",
                    (frame(axis), key, number),
                )
        self.assertEqual(self.select()["select"], 1)
        score = self.db.execute("SELECT positive_score FROM preference_decisions").fetchone()[0]
        self.assertEqual(score, 1.0)

    def test_exploration_is_opt_in_and_only_once_across_batches(self) -> None:
        self.add("Liked")
        self.rate("Liked", "yes")
        for i in range(4):
            self.add(f"Other{i}", axis=i + 1)
        self.assertEqual(self.select(limit=1)["skip"], 1)
        result = self.select(limit=2, explore=True)
        self.assertEqual((result["review"], result["skip"]), (1, 1))
        self.assertEqual(self.select(explore=True)["review"], 0)
        self.assertEqual(self.select(explore=True)["skip"], 0)
        self.assertEqual(self.speech_count(), 0)
        self.assertIsNotNone(self.feedback.current("Other1"))

    def test_exploration_does_not_suggest_a_close_negative(self) -> None:
        self.add("Liked")
        self.add("Disliked", 1)
        self.add("SameAsDisliked", 1)
        self.rate("Liked", "yes")
        self.rate("Disliked", "no", "style")
        result = self.select(explore=True)
        self.assertEqual((result["skip"], result["review"]), (1, 0))

    def test_installed_commands_select_and_report_without_optional_dependencies(self) -> None:
        self.add("Example")
        self.add("Similar")
        self.rate("Example", "yes")
        Settings("fake", self.owner, "test").save(self.home / "telegram.json")

        def command(*args: str) -> dict[str, object]:
            run = subprocess.run(
                [sys.executable, "-I", "-m", "reels", "preferences", *args],
                cwd=self.home,
                env={"REELS_HOME": str(self.home)},
                encoding="utf-8",
                capture_output=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(run.stderr, "")
            result: dict[str, object] = json.loads(run.stdout)
            return result

        self.assertEqual(command("demo")["different"], "skip")
        self.assertEqual(command("select", "--trial", "test", "--limit", "1")["select"], 1)
        status = command("status", "--trial", "test")
        self.assertEqual(status["version"], 1)
        self.assertNotIn("Example", str(status))
        self.assertNotIn("Similar", str(status))
        self.assertEqual(self.speech_count(), 1)

    def test_rollback_includes_version_speech_and_manual_requests(self) -> None:
        self.add("Good")
        self.rate("Good", "yes")
        self.add("Similar")
        self.add("Weak", 2)
        self.db.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON preference_decisions
            WHEN NEW.action = 'review' BEGIN SELECT RAISE(ABORT, 'disk'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.select(explore=True)
        for table in ("preference_versions", "preference_examples", "preference_decisions"):
            self.assertIsNone(self.db.execute(f"SELECT * FROM {table}").fetchone())
        self.assertIsNone(self.feedback.current("Weak"))
        self.assertEqual(self.speech_count(), 0)
        self.db.execute("DROP TRIGGER fail")
        self.assertEqual(self.select(explore=True)["select"], 1)
        self.assertEqual(self.speech_count(), 1)

    def test_concurrent_feedback_prevents_stale_write(self) -> None:
        self.add("Yes")
        self.rate("Yes", "yes")
        self.add("Candidate")
        with open_database(self.path) as other:

            def change(candidate: Signature, examples: list[Example]) -> Decision:
                self.assertFalse(self.db.in_transaction)
                Feedback(other, self.owner).add("Yes", "example", "Исправлено")
                return evaluate(candidate, examples)

            with patch("reels.adapters.sqlite.preferences.evaluate", side_effect=change):
                with self.assertRaisesRegex(ValueError, "изменилась"):
                    self.select()
        self.assertEqual(self.speech_count(), 0)
        self.assertIsNone(self.db.execute("SELECT * FROM preference_versions").fetchone())
        self.assertEqual(self.select()["select"], 1)

    def test_trial_binding_offline_cli_and_read_only_status(self) -> None:
        self.add("Ready")
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.home)}))
        self.enterContext(
            patch("socket.socket", side_effect=AssertionError("Попытка выхода в сеть"))
        )
        self.assertEqual(preferences("demo")["cold_start"], "review")
        with self.assertRaisesRegex(ValueError, "bot setup"):
            preferences("select", trial="test")
        Settings("fake", self.owner, "test").save(self.home / "telegram.json")
        with self.assertRaisesRegex(ValueError, "--trial"):
            preferences("select")
        with process_lock(self.data / "media.lock"), self.assertRaisesRegex(ValueError, "запущен"):
            preferences("select", trial="test")
        self.assertEqual(preferences("select", trial="test")["review"], 1)
        before = self.path.read_bytes()
        status = preferences("status", trial="test")
        self.assertEqual(status["waiting_review"], 1)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.home / "reels.sqlite3").exists())

    def test_upgrade_v7_preserves_prepared_data_and_history(self) -> None:
        path = self.home / "seven.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            old.row_factory = sqlite3.Row
            for name in (
                "001_storage.sql",
                "002_jobs.sql",
                "003_collector.sql",
                "004_bot_control.sql",
                "005_outbox.sql",
                "006_feedback.sql",
                "007_media.sql",
            ):
                old.executescript(files("reels.adapters.sqlite").joinpath(name).read_text())
            old.execute("PRAGMA application_id = 0x5245454C")
            old.execute("PRAGMA user_version = 7")
            store = CollectorStore(old, self.home, Limits())
            queue = JobQueue(old)
            for code in ("One", "Two"):
                store.save(code, example(code, code))
                lease = queue.claim("media", lease_seconds=60)
                assert lease
                save_features(
                    queue, lease, Features(dict.fromkeys(range(1, 7), frame(0)), None, 1, True)
                )
            Feedback(old, self.owner).add("One", "example")
            old.execute(
                "INSERT INTO bot_updates(bot_id, update_id, command) VALUES (9,1,'feedback')"
            )
            old.execute("INSERT INTO feedback_events VALUES (1,1,1,'yes',NULL)")
            tables = [
                r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ]
            previous = {
                t: old.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables
            }
        with open_database(path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            for table, rows in previous.items():
                self.assertEqual(
                    db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall(), rows
                )
            self.assertEqual(select_batch(JobQueue(db), self.owner, 50)["select"], 1)
        with read_database(path) as db:
            self.assertEqual(preferences_status(db, self.owner, 1)["positive"], 1)
