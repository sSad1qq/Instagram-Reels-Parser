"""Очередь и реестр без внешних библиотек, сети, моделей и настоящей ленты."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time_ns
from unittest.mock import Mock, patch

from reels.adapters.artifacts import cleanup_files
from reels.adapters.sqlite.cleanup import cleanup
from reels.adapters.sqlite.collector import CollectorStore, verify_captures
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.media import media_status, request_speech
from reels.application.collector import Limits
from reels.application.jobs import JobSpec, Lease
from reels.application.media import (
    Features,
    ModelUnavailable,
    RecognitionError,
    Segment,
    Source,
    Transcript,
    caption_vector,
)
from reels.private import make_private
from reels.runtime.locks import process_lock
from reels.runtime.media import media, run_jobs

from .test_collector import example


def features(source: Source) -> Features:
    return Features(
        {f.number: bytes([f.number]) for f in source.frames},
        caption_vector(source.caption),
        30 if source.clip else 0,
        source.has_audio,
    )


class MediaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        make_private(self.root, directory=True)
        self.path = self.root / "reels.sqlite3"
        self.db = self.enterContext(open_database(self.path))
        self.store = CollectorStore(self.db, self.root, Limits())
        self.folder = self.store.folder
        self.store.save("first", example())
        self.group = next(self.folder.iterdir())
        self.now = time_ns() // 1_000_000 + 5_000
        self.queue = JobQueue(self.db, clock_ms=lambda: self.now)
        self.speech = Mock(return_value=Transcript("speech", (Segment(0, 900, "Пример"),)))

    def prepare(self) -> dict[str, int]:
        return run_jobs(self.queue, self.folder, "media", 50, prepare=features)

    def recognize(self, show: int | None = 1) -> dict[str, int]:
        return run_jobs(self.queue, self.folder, "speech", 50, speech=self.speech, show=show)

    def clean(self, *, apply: bool = True) -> dict[str, int]:
        return cleanup(self.queue, self.folder, 50, apply=apply)

    def test_v6_capture_migrates_in_place_and_is_consumed_once(self) -> None:
        path = self.root / "v6.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            old.row_factory = sqlite3.Row
            for name in (
                "001_storage.sql",
                "002_jobs.sql",
                "003_collector.sql",
                "004_bot_control.sql",
                "005_outbox.sql",
                "006_feedback.sql",
            ):
                old.executescript(files("reels.adapters.sqlite").joinpath(name).read_text())
            old.execute("PRAGMA application_id = 0x5245454C")
            old.execute("PRAGMA user_version = 6")
            CollectorStore(old, self.root, Limits()).save("first", example())
            old.execute("INSERT INTO feedback_items VALUES (1, 7, 'Ab11', 'example', NULL)")
        with open_database(path) as db:
            jobs = JobQueue(db)
            self.assertEqual(
                run_jobs(jobs, self.folder, "media", 1, prepare=features), {"prepared": 1}
            )
            self.assertEqual(run_jobs(jobs, self.folder, "media", 1, prepare=features), {})
            self.assertEqual(
                db.execute("SELECT has_capture FROM current_feedback").fetchone()[0], 1
            )
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
        with read_database(path) as db:
            self.assertEqual(media_status(db, 1)[0]["frames"], 6)

    def test_time_order_preserves_numbers_including_ties(self) -> None:
        self.db.execute("UPDATE artifacts SET time_ms = 200 WHERE number = 6")
        self.db.execute("UPDATE artifacts SET time_ms = 50 WHERE number = 3")
        check = Mock(side_effect=features)
        run_jobs(self.queue, self.folder, "media", 1, prepare=check)
        expected = [3, 1, 2, 6, 4, 5]
        self.assertEqual([f.number for f in check.call_args.args[0].frames], expected)
        rows = self.db.execute("SELECT * FROM prepared_frames ORDER BY time_ms, number").fetchall()
        self.assertEqual([r["vector"][0] for r in rows], expected)
        self.assertIsNone(media_status(self.db, 1)[0]["speech"])
        self.assertEqual(self.recognize(None), {})
        self.speech.assert_not_called()

    def test_speech_selection_is_scoped_cached_and_reused_on_repeat_show(self) -> None:
        with self.assertRaises(ValueError):
            request_speech(self.queue, 1)
        self.store.save("other", example("other", "Other"))
        self.store.save("later", example("later"))
        self.now += 30_000
        self.assertEqual(self.prepare(), {"prepared": 2})
        pending = request_speech(self.queue, 2)
        self.assertEqual(self.recognize(3), {"speech": 1})
        self.assertEqual(self.queue.get(pending.id).state, "pending")
        self.assertEqual(self.recognize(), {"cached": 1})
        self.speech.assert_called_once()
        self.assertEqual(self.speech.call_args.args[0].path, self.group / "video.webm")
        self.assertEqual(self.recognize(None), {"speech": 1})
        self.assertEqual(self.recognize(None), {})
        with read_database(self.path) as db:
            result = db.execute("SELECT segments FROM transcripts").fetchone()[0]
            self.assertEqual(json.loads(result)[0]["text"], "Пример")
            status = str(media_status(db, 10))
            for private in ("Пример", "Ab11", self.group.name):
                self.assertNotIn(private, status)

    def test_jpegs_without_webm_keep_features_and_skip_recognizer(self) -> None:
        shot = example("no_video", "NoVideo")
        self.store.save("no_video", replace(shot, files=shot.files[1:], has_audio=None))
        self.prepare()
        self.assertEqual(self.recognize(2), {"unavailable": 1})
        self.speech.assert_not_called()
        self.assertEqual(media_status(self.db, 1)[0]["frames"], 6)

    def test_broken_input_never_reaches_model_or_another_capture(self) -> None:
        (self.group / "6.jpg").write_bytes(b"bad")
        self.assertEqual(self.prepare(), {"needs_capture": 1})
        self.assertEqual(self.queue.get(1).state, "needs_capture")
        self.assertIsNone(self.db.execute("SELECT * FROM media_features").fetchone())
        self.assertEqual(self.clean()["eligible"], 0)

    def test_mismatched_hash_and_invalid_stage_link_are_rejected(self) -> None:
        self.db.execute("UPDATE jobs SET input_hash = ?", ("f" * 64,))
        self.assertEqual(self.prepare(), {"needs_capture": 1})
        self.assertEqual(media_status(self.db, 1)[0]["frames"], 0)

    def test_offline_model_and_lost_lease_do_not_write_results(self) -> None:
        self.prepare()
        self.speech.side_effect = ModelUnavailable
        with self.assertRaises(ModelUnavailable):
            self.recognize()
        self.assertEqual(request_speech(self.queue, 1).attempts, 0)

        def late(_: object) -> Transcript:
            self.now += 61_000
            return Transcript("silence")

        self.speech.side_effect = late
        self.assertEqual(self.recognize(), {"expired": 1})
        self.assertIsNone(self.db.execute("SELECT * FROM transcripts").fetchone())
        self.speech.side_effect = None
        self.assertEqual(self.recognize(), {"speech": 1})

    def test_retry_never_records_error_as_silence(self) -> None:
        self.prepare()
        self.speech.side_effect = RecognitionError("личный текст")
        for delay in (30_000, 60_000, 0):
            self.assertEqual(self.recognize(), {"error": 1})
            self.now += delay
        job = request_speech(self.queue, 1)
        self.assertEqual(job.state, "review")
        self.assertNotIn("личный текст", str(job.reason))
        self.assertIsNone(self.db.execute("SELECT * FROM transcripts").fetchone())
        self.now += 86_400_000
        self.assertEqual(self.clean()["eligible"], 0)

    def test_insert_failure_rolls_back_completion_and_partial_results(self) -> None:
        self.db.execute("""CREATE TEMP TRIGGER failure BEFORE INSERT ON media_frames
            WHEN NEW.number = 5 BEGIN SELECT RAISE(ABORT, 'disk'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.prepare()
        self.assertEqual(self.queue.get(1).state, "running")
        for table in ("media_frames", "media_features"):
            self.assertIsNone(self.db.execute(f"SELECT * FROM {table}").fetchone())
        self.db.execute("DROP TRIGGER failure")
        self.now += 61_000
        self.assertEqual(self.prepare(), {"prepared": 1})

    def test_cleanup_protects_active_and_pending_work_then_keeps_results(self) -> None:
        self.prepare()
        self.recognize()
        self.assertEqual(self.clean()["eligible"], 0)
        self.now += 86_400_000
        self.queue.enqueue(JobSpec("judge", "Ab11", {"capture": self.group.name}))
        self.assertEqual(self.clean()["eligible"], 0)
        active = self.queue.claim("judge", lease_seconds=60)
        assert active
        self.assertEqual(self.clean()["eligible"], 0)
        self.queue.complete(active, "verdict")
        before = self.path.read_bytes()
        self.assertEqual(self.clean(apply=False)["eligible"], 1)
        self.assertEqual(before, self.path.read_bytes())
        self.assertTrue(self.group.exists())
        self.assertEqual(self.clean()["deleted"], 1)
        self.assertFalse(self.group.exists())
        self.assertEqual(self.clean()["eligible"], 0)
        self.assertEqual(self.recognize(), {"cached": 1})
        self.assertEqual(verify_captures(self.db, self.folder)["files"], 0)
        self.assertEqual(media_status(self.db, 1)[0]["frames"], 6)
        self.assertEqual(self.store.save("later", example("later")), ("new_show", 0))

    def test_after_deletion_new_speech_requires_another_capture(self) -> None:
        self.prepare()
        self.now += 86_400_000
        self.assertEqual(self.clean()["deleted"], 1)
        self.assertEqual(self.recognize(), {"needs_capture": 1})
        self.speech.assert_not_called()

    def test_cleanup_rechecks_after_hashing_and_respects_concurrent_job(self) -> None:
        self.prepare()
        self.now += 86_400_000

        def start_consumer(*args: object, **kwargs: object) -> tuple[Path, list[Path]]:
            with open_database(self.path) as db:
                request_speech(JobQueue(db), 1)
            return cleanup_files(*args, **kwargs)  # type: ignore[arg-type]

        with patch("reels.adapters.sqlite.cleanup.cleanup_files", side_effect=start_consumer):
            self.assertEqual(self.clean()["busy"], 1)
        self.assertTrue(self.group.exists())
        self.assertEqual(self.recognize(), {"speech": 1})
        self.assertEqual(self.clean()["deleted"], 1)

    def test_interrupted_cleanup_recovers_and_never_touches_other_files(self) -> None:
        self.prepare()
        self.now += 86_400_000
        original = Path.unlink

        def interrupt(path: Path) -> None:
            original(path)
            raise OSError("сбой")

        with patch.object(Path, "unlink", interrupt):
            self.assertEqual(self.clean()["failed"], 1)
        self.assertEqual(len(list(self.group.iterdir())), 6)
        with self.assertRaisesRegex(ValueError, "Прервана"):
            verify_captures(self.db, self.folder)
        with self.assertRaisesRegex(ValueError, "очистку"):
            request_speech(self.queue, 1)
        self.now += 30_000
        self.assertEqual(self.clean()["deleted"], 1)
        self.assertFalse(self.group.exists())

    def test_cleanup_refuses_symlink_extra_file_and_bad_checksum(self) -> None:
        self.prepare()
        self.now += 86_400_000
        link = self.group / "2.jpg"
        moved = self.root / "original.jpg"
        link.rename(moved)
        link.symlink_to(moved)
        self.assertEqual(self.clean()["failed"], 1)
        self.assertTrue(moved.is_file())
        link.unlink()
        moved.rename(link)
        self.now += 30_000
        extra = self.group / "note"
        extra.write_text("личное")
        self.assertEqual(self.clean()["failed"], 1)
        self.assertTrue(extra.exists())
        extra.unlink()
        self.now += 60_000
        link.write_bytes(b"wrong")
        self.assertEqual(self.clean()["failed"], 1)
        self.assertEqual(len(list(self.group.iterdir())), 7)

    def test_status_uses_read_only_db_and_cleanup_respects_collector_lock(self) -> None:
        with patch.dict(os.environ, {"REELS_HOME": str(self.root)}):
            before = self.path.read_bytes()
            for action in ("status", "cleanup"):
                media(action, trial=None, limit=1, show=None, apply=False)
            self.assertEqual(before, self.path.read_bytes())
            with process_lock(self.root / "collector.active"), self.assertRaises(ValueError):
                media("cleanup", trial=None, limit=1, show=None, apply=True)
            with self.assertRaises(ValueError):
                media("prepare", trial="absent", limit=1, show=None, apply=False)
            self.assertFalse((self.root / "trials").exists())

    def test_expired_cleanup_cannot_delete_files(self) -> None:
        self.prepare()
        self.now += 86_400_000

        def slow_hash(*args: object, **kwargs: object) -> tuple[Path, list[Path]]:
            self.now += 61_000
            return cleanup_files(*args, **kwargs)  # type: ignore[arg-type]

        with patch("reels.adapters.sqlite.cleanup.cleanup_files", side_effect=slow_hash):
            self.assertEqual(self.clean()["busy"], 1)
        self.assertEqual(verify_captures(self.db, self.folder)["files"], 7)
        self.assertEqual(self.clean()["deleted"], 1)

    def test_incomplete_features_do_not_allow_cleanup(self) -> None:
        self.prepare()
        self.now += 86_400_000
        self.db.execute("DELETE FROM media_frames WHERE number = 2")
        with self.assertRaisesRegex(ValueError, "признаков"):
            verify_captures(self.db, self.folder)
        self.assertEqual(self.clean()["failed"], 1)
        self.assertEqual(len(list(self.group.iterdir())), 7)

    def test_speech_job_cannot_use_another_reel(self) -> None:
        from reels.application.media import speech_spec

        self.store.save("second", example("second", "Other"))
        self.prepare()
        self.queue.enqueue(speech_spec("Other", self.group.name))
        self.assertEqual(self.recognize(None), {"needs_capture": 1})
        self.speech.assert_not_called()

    def test_lease_extension_keeps_long_task_and_database_is_available(self) -> None:
        from concurrent.futures import wait
        from threading import Event

        release = Event()
        old_renew = self.queue.renew

        def slow(source: Source) -> Features:
            with open_database(self.path) as db:
                db.execute("INSERT INTO collector_pause VALUES (1, 'test')")
            self.assertTrue(release.wait(2))
            self.now += 40_000
            return features(source)

        def renew(lease: Lease, *, lease_seconds: int) -> Lease:
            self.now += 40_000
            result = old_renew(lease, lease_seconds=lease_seconds)
            release.set()
            return result

        with (
            patch.object(self.queue, "renew", side_effect=renew) as extension,
            patch("reels.runtime.media.wait", side_effect=[wait([]), Mock(done=True)]),
        ):
            self.assertEqual(
                run_jobs(self.queue, self.folder, "media", 1, prepare=slow), {"prepared": 1}
            )
            extension.assert_called_once()
        self.assertEqual(self.store.paused(), "test")

    def test_inspect_is_explicit_and_has_ordered_timeline(self) -> None:
        self.prepare()
        self.recognize()
        with patch.dict(os.environ, {"REELS_HOME": str(self.root)}):
            before = self.path.read_bytes()
            view = media("inspect", trial=None, limit=1, show=1, apply=False)
            self.assertEqual(
                view["frames"], [{"number": i, "time_ms": i * 100} for i in range(1, 7)]
            )
            self.assertEqual(view["segments"], [{"text": "Пример", "start_ms": 0, "end_ms": 900}])
            with self.assertRaises(ValueError):
                media("inspect", trial=None, limit=1, show=99, apply=False)
            self.assertEqual(self.path.read_bytes(), before)

    def test_delayed_cleanup_does_not_block_other_reels_in_small_batches(self) -> None:
        self.store.save("second", example("second", "Other"))
        self.prepare()
        self.now += 86_400_000
        self.db.execute("UPDATE captures SET keep_until = '2000-01-01' WHERE show_id = 1")
        (self.group / "extra").touch()
        self.assertEqual(cleanup(self.queue, self.folder, 1, apply=True)["failed"], 1)
        self.assertEqual(cleanup(self.queue, self.folder, 1, apply=True)["deleted"], 1)
        rows = media_status(self.db, 2)
        self.assertEqual([r["cleanup"] for r in rows], ["done", "pending"])
        self.assertTrue(self.group.exists())
