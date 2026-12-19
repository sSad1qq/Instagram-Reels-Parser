"""Без сети и Playwright. Показы, файлы и очередь должны согласоваться после перезапуска."""

import os
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from importlib.resources import files
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.artifacts import verify_file
from reels.adapters.sqlite.collector import CollectorStore, artifacts, verify_captures
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.storage import authors, counts, history, load_sample, save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.collector import Capture, CollectionPaused, Limits, MediaFile
from reels.application.jobs import JobSpec
from reels.application.probe import FRAME_COUNT, Media, Sample
from reels.domain.observation import Metric
from reels.private import is_private, make_private


def example(session: str = "first", code: str = "Ab11") -> Capture:
    obs = replace(
        synthetic_observation(),
        session_id=session,
        reel_code=code,
        source_url=f"https://www.instagram.com/reel/{code}/",
    )
    sample = Sample(1, obs, None, Media(True, True, "decoded"))
    frames = tuple(
        MediaFile(i, 100 * i, b"\xff\xd8" + bytes([i]) + b"\xff\xd9")
        for i in range(1, FRAME_COUNT + 1)
    )
    return Capture(sample, (MediaFile(0, 0, b"\x1aE\xdf\xa3webm"), *frames), True)


def _interrupted_writer(root: Path, during: bool) -> None:
    # Завершаем только дочерний процесс без выхода из контекстных менеджеров.
    with open_database(root / "reels.sqlite3") as db:
        store = CollectorStore(db, root, Limits())
        if during:
            db.create_function("stop_test", 0, lambda: os._exit(37))
            db.execute("""CREATE TEMP TRIGGER interrupt AFTER INSERT ON artifacts
                WHEN NEW.number = 2 BEGIN SELECT stop_test(); END""")
        store.save("next", example("next", "Next"))
        os._exit(38)


class CollectorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        make_private(self.root, directory=True)
        self.path = self.root / "reels.sqlite3"
        self.db = self.enterContext(open_database(self.path))
        self.store = CollectorStore(self.db, self.root, Limits())
        self.first = example()

    def test_repeat_after_restart_reuses_files_and_finished_job(self) -> None:
        self.assertEqual(self.store.save("first", self.first), ("new_reel", 7))
        self.assertEqual(self.store.save("first", self.first), ("unchanged", 0))
        queue = JobQueue(self.db)
        lease = queue.claim("media", lease_seconds=60)
        assert lease
        key = lease.spec.inputs["capture"]
        self.assertEqual(lease.spec.inputs, {"capture": key})
        self.assertEqual(lease.spec.reel_code, "Ab11")
        queue.complete(lease, "done-1")
        self.db.close()

        later = example("later")
        obs = later.sample.observation
        assert obs
        later = replace(
            later,
            sample=replace(
                later.sample,
                observation=replace(obs, authors=("new_author",), likes=Metric(raw="5", value=5)),
            ),
        )
        with open_database(self.path) as db:
            store = CollectorStore(db, self.root, Limits())
            self.assertEqual(store.save("later", later), ("new_show", 0))
            self.assertEqual(counts(db), {"publications": 1, "shows": 2})
            self.assertIn("new_author", authors(db, "Ab11"))
            self.assertEqual(len(history(db, "Ab11")), 2)
            self.assertEqual(load_sample(db, "later", 1), later.sample)
            self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            self.assertEqual(JobQueue(db).get(lease.job_id).state, "done")
            self.assertEqual(store.backlog(), 0)
            self.assertEqual(list(store.folder.iterdir()), [store.folder / key])
            entries = artifacts(db, key)
            self.assertEqual(len(entries), 7)
            self.assertEqual(store.used, sum(file.size for file in entries))
            for file, src in zip(entries, self.first.files, strict=True):
                path = verify_file(store.folder, key, file)
                self.assertEqual(file.number, src.number)
                self.assertEqual(file.time_ms, src.time_ms)
                self.assertEqual(path.read_bytes(), src.data)
                self.assertTrue(is_private(path))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_skip_has_only_position_and_reason(self) -> None:
        skip = Capture(Sample(1, None, "смена карточки"))
        self.assertEqual(self.store.save("first", skip), ("skipped", 0))
        self.assertEqual(load_sample(self.db, "first", 1), skip.sample)
        self.assertEqual(counts(self.db), {"publications": 0, "shows": 1})
        self.assertEqual(self.store.backlog(), 0)
        self.assertEqual(list(self.store.folder.iterdir()), [])
        with self.assertRaises(ValueError):
            self.store.save("first", self.first)
        self.assertEqual(list(self.store.folder.iterdir()), [])

    def test_legacy_observation_gets_its_first_capture(self) -> None:
        save_sample(self.db, "first", self.first.sample)
        later = example("later")
        only_frames = Capture(later.sample, later.files[1:])
        self.assertEqual(self.store.save("later", only_frames), ("new_show", 6))
        self.assertIsNone(self.db.execute("SELECT has_audio FROM captures").fetchone()[0])
        self.assertEqual(self.store.backlog(), 1)
        self.assertEqual(self.store.save("first", self.first), ("unchanged", 0))
        self.assertEqual(self.store.save("case", example("case", "ab11")), ("new_reel", 7))

    def test_job_failure_rolls_back_even_after_file_rename(self) -> None:
        self.db.execute("""CREATE TRIGGER broken BEFORE INSERT ON artifacts
            WHEN NEW.number = 4 BEGIN SELECT RAISE(ABORT, 'test'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save("first", self.first)
        for table in ("shows", "publications", "measurements", "jobs", "artifacts", "captures"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(list(self.store.folder.iterdir()), [])
        self.db.execute("DROP TRIGGER broken")
        self.assertEqual(self.store.save("first", self.first), ("new_reel", 7))

    def test_missing_corrupt_or_unwritten_input_does_not_create_job(self) -> None:
        for bad in (
            self.first.files[:-1],
            self.first.files[::-1],
            (MediaFile(0, 0, b"not a video"), *self.first.files[1:]),
            (*self.first.files[:-1], MediaFile(6, 20, b"not a frame")),
        ):
            with self.assertRaises(ValueError):
                self.store.save("first", replace(self.first, files=bad))
        with patch("os.fsync", side_effect=OSError), self.assertRaises(OSError):
            self.store.save("first", self.first)
        self.assertEqual(list(self.store.folder.iterdir()), [])
        self.assertEqual(counts(self.db)["shows"], 0)
        self.assertEqual(self.store.backlog(), 0)

    def test_last_slot_is_rechecked_before_commit_and_reopens_after_drain(self) -> None:
        store = CollectorStore(self.db, self.root, Limits(queue=1))
        store.ready()
        store.save("first", self.first)
        queue = JobQueue(self.db)
        with self.assertRaises(CollectionPaused):
            store.ready()
        lease = queue.claim("media", lease_seconds=60)
        assert lease
        with self.assertRaises(CollectionPaused):
            store.save("other", example("other", "Other"))
        self.assertEqual(len(list(store.folder.iterdir())), 1)
        self.assertEqual(counts(self.db)["shows"], 1)
        queue.complete(lease, "ready")
        store.ready()
        self.assertEqual(store.save("other", example("other", "Other")), ("new_reel", 7))

    def test_source_pause_survives_restart_and_does_not_pause_workers(self) -> None:
        self.store.save("first", self.first)
        self.store.pause("Требуется ручная проверка входа")
        self.db.close()
        with open_database(self.path) as db:
            store = CollectorStore(db, self.root, Limits())
            with self.assertRaisesRegex(CollectionPaused, "входа"):
                store.ready()
            self.assertIsNotNone(JobQueue(db).claim("media", lease_seconds=60))
            store.ready(resume=True)
            store.save("skip", Capture(Sample(1, None, "смена карточки")), resume=True)
            self.assertTrue(store.paused())
            store.save("second", example("second"), resume=True)
            self.assertIsNone(store.paused())
            store.ready()

    def test_storage_limit_and_checksum_failure(self) -> None:
        small = CollectorStore(self.db, self.root, Limits(media_bytes=3))
        with self.assertRaises(CollectionPaused):
            small.save("first", self.first)
        self.assertEqual(list(small.folder.iterdir()), [])
        with patch("shutil.disk_usage") as disk, self.assertRaises(CollectionPaused):
            disk.return_value.free = 0
            self.store.ready()
        self.store.save("first", self.first)
        small = CollectorStore(self.db, self.root, Limits(media_bytes=3))
        with self.assertRaises(CollectionPaused):
            small.ready()
        key = self.db.execute("SELECT id FROM captures").fetchone()[0]
        entry = artifacts(self.db, key)[0]
        path = verify_file(self.store.folder, key, entry)
        path.write_bytes(b"x" * entry.size)
        with self.assertRaisesRegex(ValueError, "сумма"):
            verify_file(self.store.folder, key, entry)
        path.unlink()
        with self.assertRaises(ValueError):
            verify_file(self.store.folder, key, entry)

    def test_recovery_keeps_live_and_recent_groups(self) -> None:
        self.store.save("first", self.first)
        folder = self.store.folder
        live = next(folder.iterdir())
        os.utime(live, (1, 1))
        for name in ("b" * 32, "c" * 32 + ".part", "other", "d" * 32):
            orphan = folder / name
            orphan.mkdir()
            (orphan / "1.jpg").write_bytes(b"one")
            if name != "d" * 32:
                os.utime(orphan, (1, 1))
        (folder / ("e" * 32)).symlink_to(folder / "other")
        store = CollectorStore(self.db, self.root, Limits())
        self.assertEqual(store.used, self.store.used + 3)
        self.assertEqual(
            {p.name for p in folder.iterdir()}, {live.name, "other", "d" * 32, "e" * 32}
        )

    def test_upgrade_v2_preserves_existing_job(self) -> None:
        path = self.root / "v2.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            old.row_factory = sqlite3.Row
            for name in ("001_storage.sql", "002_jobs.sql"):
                old.executescript(files("reels.adapters.sqlite").joinpath(name).read_text())
            old.execute("PRAGMA application_id = 0x5245454C")
            old.execute("PRAGMA user_version = 2")
            save_sample(old, "first", self.first.sample)
            job = JobQueue(old).enqueue(JobSpec("media", "Ab11", {"video": "original"}))
        with open_database(path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(JobQueue(db).get(job.id), job)
            self.assertEqual(load_sample(db, "first", 1), self.first.sample)
            self.assertEqual(db.execute("SELECT count(*) FROM captures").fetchone()[0], 0)
            self.assertEqual(verify_captures(db, self.store.folder)["captures"], 0)

    def test_verify_detects_lost_capture_and_changed_queue_key(self) -> None:
        self.store.save("first", self.first)
        digest = self.db.execute("SELECT input_hash FROM jobs").fetchone()[0]
        self.db.execute("UPDATE jobs SET input_hash = ?", ("0" * 64,))
        with self.assertRaisesRegex(ValueError, "связь"):
            verify_captures(self.db, self.store.folder)
        self.db.execute("UPDATE jobs SET input_hash = ?", (digest,))
        self.db.execute("DELETE FROM artifacts")
        self.db.execute("DELETE FROM captures")
        self.assertEqual(self.db.execute("PRAGMA foreign_key_check").fetchall(), [])
        with self.assertRaisesRegex(ValueError, "Нет захвата"):
            verify_captures(self.db, self.store.folder)

    def test_verify_is_read_only_and_detects_broken_links_and_files(self) -> None:
        from reels.runtime.storage import verify_storage

        self.store.save("first", self.first)
        self.store.save("second", example("second", "Other"))
        before = self.path.read_bytes()
        with patch.dict(os.environ, {"REELS_HOME": str(self.root)}):
            result = verify_storage(None)
            self.assertEqual(result["videos"], 2)
            self.assertEqual(result["files"], 14)
            self.assertEqual(result["media_bytes"], self.store.used)
            self.assertEqual(self.path.read_bytes(), before)
            job = self.db.execute("SELECT id, inputs FROM jobs ORDER BY id").fetchone()
            self.db.execute("UPDATE jobs SET inputs = '{}' WHERE id = ?", (job[0],))
            with self.assertRaisesRegex(ValueError, "связь"):
                verify_storage(None)
            self.db.execute("UPDATE jobs SET inputs = ? WHERE id = ?", (job[1], job[0]))
            shot = next(self.store.folder.glob("*/2.jpg"))
            shot.write_bytes(b"bad")
            with self.assertRaisesRegex(ValueError, "файл 2"):
                verify_storage(None)

    def test_interruption_during_write_and_immediately_after_commit(self) -> None:
        self.store.save("first", self.first)
        self.db.close()
        for during, expected in ((True, 1), (False, 2)):
            child = get_context("spawn").Process(
                target=_interrupted_writer, args=(self.root, during)
            )
            child.start()
            try:
                child.join(15)
                self.assertEqual(child.exitcode, 37 if during else 38)
            finally:
                if child.is_alive():
                    child.kill()
                    child.join(5)
                child.close()

            with open_database(self.path) as db:
                store = CollectorStore(db, self.root, Limits())
                self.assertEqual(counts(db), {"publications": expected, "shows": expected})
                self.assertEqual(store.backlog(), expected)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(len(list(store.folder.iterdir())), 2)
                for folder in store.folder.iterdir():
                    os.utime(folder, (1, 1))
                recovered = CollectorStore(db, self.root, Limits())
                self.assertEqual(len(list(recovered.folder.iterdir())), expected)
                if not during:
                    self.assertEqual(
                        recovered.save("next", example("next", "Next")), ("unchanged", 0)
                    )
                    self.assertEqual(recovered.backlog(), expected)
