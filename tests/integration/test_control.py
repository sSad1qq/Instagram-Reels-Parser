"""Проверка команд на постоянной базе с показами, заданиями и паузами источника."""

import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.control import (
    collection_enabled,
    local_command,
    next_offset,
    process_update,
)
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.storage import save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.collector import CollectionPaused, Limits, ManualPause
from reels.application.control import reply
from reels.application.jobs import JobSpec
from reels.application.probe import Sample
from reels.runtime.locks import collector_active, process_lock


class ControlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "reels.sqlite3"

    def test_v3_upgrade_preserves_measurements_queue_and_source_pause(self) -> None:
        obs = synthetic_observation()
        with closing(sqlite3.connect(self.path, autocommit=True)) as old:
            old.row_factory = sqlite3.Row
            for name in ("001_storage.sql", "002_jobs.sql", "003_collector.sql"):
                old.executescript(files("reels.adapters.sqlite").joinpath(name).read_text())
            old.execute("PRAGMA application_id = 0x5245454C")
            old.execute("PRAGMA user_version = 3")
            save_sample(old, obs.session_id, Sample(1, obs, None))
            job = JobQueue(old).enqueue(JobSpec("media", obs.reel_code, {"video": "input"}))
            old.execute("INSERT INTO collector_pause VALUES (1, 'Лента не меняется')")
        with open_database(self.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0], 2)
            self.assertEqual(JobQueue(db).get(job.id), job)
            status = local_command(db, "status")
            self.assertEqual(status.source_pause, "Лента не меняется")
            self.assertEqual(status.shows, 1)
            self.assertTrue(status.enabled)
            self.assertEqual(next_offset(db, 100), 0)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_offset_and_pause_rollback_together_then_replay_after_restart(self) -> None:
        with open_database(self.path) as db:
            db.execute("""CREATE TEMP TRIGGER fail_pause AFTER UPDATE ON control_settings
                       BEGIN SELECT RAISE(ABORT, 'fail'); END""")
            with self.assertRaises(sqlite3.IntegrityError):
                process_update(db, 9, 12, "pause")
            self.assertTrue(collection_enabled(db))
            self.assertEqual(next_offset(db, 9), 0)
            db.execute("DROP TRIGGER fail_pause")
            process_update(db, 9, 12, "pause")
        with open_database(self.path) as db:
            self.assertFalse(collection_enabled(db))
            self.assertEqual(next_offset(db, 9), 13)
            process_update(db, 9, 16, "resume")
            self.assertIsNone(process_update(db, 9, 12, "pause"))
            self.assertTrue(collection_enabled(db))
            self.assertEqual(next_offset(db, 9), 17)
            self.assertEqual(next_offset(db, 10), 0)
            process_update(db, 10, 12, "pause")
            self.assertFalse(collection_enabled(db))
            self.assertEqual(next_offset(db, 9), 17)
            db.execute("UPDATE bot_updates SET received_at=0 WHERE bot_id=9")
            self.assertEqual(next_offset(db, 9), 0)
            process_update(db, 9, 1, "resume")
            self.assertEqual(next_offset(db, 9), 2)
            self.assertTrue(collection_enabled(db))

    def test_manual_pause_does_not_unlock_source_or_stop_the_queue(self) -> None:
        with open_database(self.path) as db, open_database(self.path) as other:
            store = CollectorStore(db, self.root, Limits())
            obs = synthetic_observation()
            queue = JobQueue(db)
            queue.save_and_enqueue(
                obs.session_id, Sample(1, obs, None), stage="media", inputs={"v": "1"}
            )
            process_update(other, 50, 1, "pause")
            with self.assertRaises(ManualPause):
                store.ready(resume=True)
            self.assertIsNotNone(queue.claim("media", lease_seconds=60))
            store.pause("Требуется ручная проверка входа")
            process_update(other, 50, 2, "resume")
            with self.assertRaisesRegex(CollectionPaused, "входа"):
                store.ready()
            store.ready(resume=True)
            self.assertIsNotNone(store.paused())

    def test_status_uses_shows_not_jobs_and_never_relays_untrusted_content(self) -> None:
        with open_database(self.path) as db:
            obs = synthetic_observation()
            save_sample(db, obs.session_id, Sample(1, obs, None))
            save_sample(db, obs.session_id, Sample(2, replace(obs, position=2), None))
            save_sample(db, obs.session_id, Sample(3, None, "secret"))
            db.execute("INSERT INTO collector_pause VALUES (1, 'secret')")
            JobQueue(db).enqueue(JobSpec("media", obs.reel_code, {"video": "secret"}))
            status = local_command(db, "status")
            text = reply("status", status, active=False, trial="test06")
            for part in (
                "Тест · test06",
                "Показов — 3",
                "Уникальных роликов — 1",
                "Повторов — 1",
                "Пропусков — 1",
                "В очереди — 1",
                "01.01.2026 12:00:00 UTC",
                "Источник на паузе",
                "не запущен",
            ):
                self.assertIn(part, text)
            for hidden in ("secret", obs.reel_code, obs.source_url, *obs.authors):
                self.assertNotIn(hidden, text)

    def test_local_recovery_only_affects_the_selected_database(self) -> None:
        trial = self.root / "trials" / "sample"
        trial.mkdir(parents=True)
        with open_database(self.path) as main, open_database(trial / "reels.sqlite3") as db:

            def cli(action: str) -> str:
                p = subprocess.run(
                    [sys.executable, "-I", "-m", "reels", "bot", action, "--trial", "sample"],
                    env={"REELS_HOME": str(self.root)},
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=10,
                )
                self.assertEqual(p.stderr, "")
                return p.stdout

            self.assertFalse(collector_active(trial))
            with process_lock(trial / "collector.active"):
                self.assertIn("🟢 Сборщик запущен", cli("status"))
                self.assertFalse(collector_active(self.root))
                self.assertIn("пауза включена", cli("pause"))
                self.assertFalse(collection_enabled(db))
                self.assertTrue(collection_enabled(main))
                self.assertIn("пауза снята", cli("resume"))
                self.assertTrue(collection_enabled(db))
            self.assertIn("не запущен", cli("status"))
            self.assertFalse((self.root / "telegram.json").exists())

    def test_bot_demo_needs_no_secrets_browser_or_home(self) -> None:
        p = subprocess.run(
            [sys.executable, "-I", "-m", "reels", "bot", "demo"],
            env={"REELS_HOME": str(self.root)},
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(p.stdout.count("пауза включена"), 1)
        self.assertEqual(p.stdout.count("пауза снята"), 1)
        self.assertEqual(p.stderr, "")
        self.assertEqual(os.listdir(self.root), [])
