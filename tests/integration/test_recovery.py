"""Проверки аварий на временных данных. Ни один тест не требует внешней сети."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from importlib.resources import files
from io import StringIO
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from reels.adapters.sqlite.cleanup import cleanup
from reels.adapters.sqlite.control import next_offset, process_reason, process_update
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.recovery import confirm, status
from reels.adapters.sqlite.runtime import calls, next_session, reserve, schedule
from reels.application.jobs import JobSpec, LeaseLost
from reels.application.media import FRAME_VECTOR_SIZE, pack_vector
from reels.private import is_private
from reels.runtime.bot import Settings
from reels.runtime.cli import main
from reels.runtime.config import Config, Location, Permissions
from reels.runtime.judge import run_judge
from reels.runtime.locks import process_lock
from reels.runtime.media import run_jobs
from reels.runtime.recovery import backup, restore, verify
from reels.runtime.scheduler import tick
from reels.runtime.sender import sender
from reels.runtime.supervisor import worker_loop

from .schema import remove_telegram_changes
from .test_collector import example
from .test_judge import SPEECH, answer
from .test_preferences import PreferenceFixture


def _interrupted_restore(archive: Path, dest: Path, source: Path) -> None:
    with patch("reels.runtime.recovery.restore_state", side_effect=lambda path: os._exit(37)):
        restore(archive, dest, source)


class RecoveryTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.loc = Location(self.home.resolve(), "test")
        self.archive = self.base / "archive"
        self.restored = Location(self.base / "restored", "test")

    def copy(self) -> dict[str, object]:
        report = backup(self.loc, self.archive)
        self.assertEqual(report, verify(self.archive))
        return restore(self.archive, self.restored.root, self.loc.root)

    def test_schedule_three_simulated_days_cross_midnight_without_second_card(self) -> None:
        self.add("Example")
        self.rate("Example", "yes")
        key = self.add("New")
        vector = pack_vector([0.8, 0.6] + [0.0] * (FRAME_VECTOR_SIZE - 2))
        self.db.execute("UPDATE media_frames SET vector=? WHERE capture_id=?", (vector, key))
        self.select()
        run_jobs(self.queue, self.store.folder, "speech", 1, speech=lambda clip: SPEECH)
        client = Mock()
        client.evaluate.return_value = answer()
        run_judge(self.queue, self.owner, self.store.folder, client)
        settings = Settings("test", self.owner, "test")
        settings.save(self.loc.root / "telegram.json")
        config = Config(digest_at="22:00")
        now = datetime(2026, 12, 18, 19, 30, tzinfo=UTC)
        self.assertEqual(tick(self.loc, config, Permissions(), "first", now=now)["digest"], "saved")
        result = self.copy()
        self.assertEqual(result["deliveries"], {"pending": 1})
        confirm(self.restored.database, "test", str(result["restore_id"]), [1])
        settings.save(self.restored.root / "telegram.json")
        for day in range(3):
            for attempt in range(2):
                at = now + timedelta(days=day, hours=3)
                report = tick(self.restored, config, Permissions(), "test", now=at)
                self.assertEqual(
                    report["digest"], "already_saved" if not day or attempt else "saved"
                )
        with read_database(self.restored.database) as db:
            days = [r[0] for r in db.execute("SELECT day FROM digests ORDER BY id")]
            self.assertEqual(days, ["2026-12-18", "2026-12-19", "2026-12-20"])
            for table in ("deliveries", "digest_items", "judgments", "judge_calls", "transcripts"):
                rows = db.execute(f"SELECT * FROM {table}").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows, self.db.execute(f"SELECT * FROM {table}").fetchall())
            self.assertFalse(db.execute("SELECT * FROM delivery_attempts").fetchall())
        client.evaluate.assert_called_once()

    def test_expired_claim_pauses_reservations_positions_and_session_survive(self) -> None:
        self.add("Selected")
        self.rate("Selected", "yes")
        self.select()
        now = datetime(2026, 12, 18, 19, 30, tzinfo=UTC)
        schedule(self.db, "collector", now, ("18:00",), 3)
        session = next_session(self.db)
        assert session
        self.store.save(session[1], example(session[1], "More"))
        old = self.queue.claim("media", lease_seconds=60)
        assert old
        self.queue.enqueue(JobSpec("judge", "Selected", {"candidate": "1"}))
        lease = self.queue.claim("judge", lease_seconds=3600)
        assert lease
        self.assertTrue(reserve(self.db, now.date(), 1, lease))
        self.queue.pause(lease, "quota_exhausted")
        # claim любого этапа сам возвращает просроченные выдачи. Имитируем сбой после него.
        self.db.execute("UPDATE jobs SET lease_until_ms=0 WHERE id=?", (old.job_id,))
        self.store.pause("Нужен вход")
        process_update(self.db, 23, 1000, "pause")
        process_update(self.db, 23, 50, "status")
        process_update(self.db, 99, 123, "status")
        before = self.path.read_bytes()
        result = self.copy()
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(result["last_updates"], [50, 123])
        self.assertEqual(
            result["pauses"],
            {"manual": True, "source": True, "jobs": {"judge": "quota_exhausted"}},
        )
        self.assertEqual(result["remaining"], 2)
        self.assertEqual(result["reserved_without_result"], 1)
        self.assertEqual(result["expired"], 1)
        self.assertTrue(result["blocked"])
        path = self.restored.database
        with read_database(path) as db:
            self.assertEqual(next_offset(db, 23), 51)
            self.assertEqual(next_session(db), next_session(self.db))
            self.assertEqual(calls(db, now.date()), 1)
            self.assertEqual(JobQueue(db).pause_reason("judge"), "quota_exhausted")
            for table in (
                "feedback_events",
                "preference_examples",
                "collector_pause",
                "runtime_calls",
                "runtime_schedule",
                "control_settings",
            ):
                self.assertEqual(
                    db.execute(f"SELECT * FROM {table}").fetchall(),
                    self.db.execute(f"SELECT * FROM {table}").fetchall(),
                )
        confirm(path, "test", str(result["restore_id"]), [])
        with open_database(path) as db:
            queue = JobQueue(db)
            self.assertEqual(queue.recover_expired(), 0)
            new = queue.claim("media", lease_seconds=60)
            assert new
            self.assertEqual(new.job_id, old.job_id)
            self.assertGreater(new.number, old.number)
            with self.assertRaises(LeaseLost):
                queue.complete(old, "late")
            self.assertFalse(reserve(db, now.date(), 1, new))
        self.assertEqual(self.queue.get(old.job_id).state, "running")

    def test_lost_receipt_pending_and_wrong_confirmation_cannot_send(self) -> None:
        self.add("Lost")
        self.add("Waiting")
        box = Outbox(self.db, self.owner)
        first = box.enqueue(1, "Первая")
        second = box.enqueue(2, "Вторая")
        self.assertIsNotNone(box.claim(first.id))
        self.assertIsNotNone(Outbox(self.db, 33).enqueue(2, "Другой"))
        self.assertIsNotNone(Outbox(self.db, 33).claim())
        result = self.copy()
        self.assertEqual(result["interrupted"], 2)
        self.assertEqual(result["deliveries"], {"unknown": 2, "pending": 1})
        self.assertEqual(box.get(first.id).state, "sending")
        loc = self.restored
        token = str(result["restore_id"])
        self.assertNotIn("Lost", json.dumps(result))
        self.assertNotIn("recipient_id", json.dumps(result))
        review = status(loc.database, "test", review=True)
        self.assertIn("Lost", json.dumps(review))
        cards = review["cards"]
        assert isinstance(cards, list)
        self.assertEqual(cards[1]["url"], cards[2]["url"])
        self.assertEqual([c["recipient_id"] for c in cards], [self.owner, self.owner, 33])
        self.assertIsNone(cards[0]["message_id"])
        Settings("123:" + "A" * 36, self.owner, "test").save(loc.root / "telegram.json")
        loc.config.write_text("delivery_enabled = true\n", encoding="utf-8")
        with (
            patch.dict(os.environ, REELS_HOME=str(loc.root)),
            patch("reels.runtime.sender.send_card") as manual,
            patch("reels.runtime.workers.send_card") as worker,
        ):
            with self.assertRaisesRegex(ValueError, "сверки"):
                sender("run", trial="test", send=True, all_ready=True)
            with self.assertRaisesRegex(ValueError, "сверки"):
                worker_loop("sender", loc, Permissions(send=True), "test", once=True)
            manual.assert_not_called()
            worker.assert_not_called()
        with open_database(loc.database, recovery=True) as db, self.assertRaises(ValueError):
            Outbox(db, self.owner).claim()
        for trial, key, ids in (
            (None, token, [2]),
            ("test", "incorrect", [2]),
            ("test", token, []),
            ("test", token, [1, 2]),
            ("test", token, [2, 2]),
        ):
            with self.assertRaises(ValueError):
                confirm(loc.database, trial, key, ids)
            self.assertTrue(status(loc.database, "test")["blocked"])
        confirm(loc.database, "test", token, [second.id])
        with self.assertRaises(ValueError):
            confirm(loc.database, "test", token, [second.id])
        with open_database(loc.database) as db:
            recovered = Outbox(db, self.owner)
            self.assertEqual(recovered.recover(), 0)
            self.assertIsNone(recovered.claim(first.id))
            self.assertEqual(recovered.to_review()[0].outcome, "interrupted")
            self.assertEqual(recovered.get(second.id).attempts, 0)
            self.assertTrue(recovered.resolve(recovered.to_review()[0].key, "sent"))
            self.assertIsNone(recovered.claim(first.id))
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_attempts").fetchone()[0], 2)

    def test_delivery_attempts_and_confirmed_receipts_are_checked(self) -> None:
        self.add("Post")
        box = Outbox(self.db, self.owner, clock_ms=lambda: 0)
        box.enqueue(1, "Первая")
        lease = box.claim()
        assert lease
        box.finish(lease, "rate_limited", retry_after=1)
        box = Outbox(self.db, self.owner, clock_ms=lambda: 1001)
        lease = box.claim()
        assert lease
        box.finish(lease, "unknown")
        self.assertTrue(box.resolve(box.to_review()[0].key, "retry"))
        lease = box.claim()
        assert lease
        box.finish(lease, "sent", message_id=234)
        restored = self.copy()
        self.assertEqual(restored["deliveries"], {"sent": 1})
        cards = status(self.restored.database, "test", review=True)["cards"]
        assert isinstance(cards, list)
        self.assertEqual(cards[0]["message_id"], 234)
        self.assertEqual(cards[0]["attempts"], 3)
        self.assertFalse(cards[0]["confirmed_by_owner"])
        # Каждая строка по отдельности корректна, но повторять доставленную карточку нельзя.
        with open_database(self.restored.database, recovery=True) as db:
            db.execute("UPDATE deliveries SET message_id=NULL, state='pending', available_at_ms=0")
        with self.assertRaisesRegex(ValueError, "журналом"):
            confirm(self.restored.database, "test", str(restored["restore_id"]), [1])
        with self.assertRaisesRegex(ValueError, "сверки"), open_database(self.restored.database):
            self.fail("Открыта повреждённая база")
        self.db.execute("DELETE FROM delivery_attempts WHERE number = 2")
        with self.assertRaisesRegex(ValueError, "журналом"):
            backup(self.loc, self.base / "broken")
        self.assertFalse((self.base / "broken").exists())

    def test_previous_archive_is_checked_in_place_and_only_the_restore_is_upgraded(self) -> None:
        self.add("First")
        self.rate("First", "no", "style")
        info = backup(self.loc, self.archive)
        path = self.archive / "snapshot.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            remove_telegram_changes(old)
            old.execute("ALTER TABLE recovery_hold RENAME TO new_hold")
            old.executescript(
                files("reels.adapters.sqlite").joinpath("012_recovery.sql").read_text()
            )
            old.executescript("""INSERT INTO recovery_hold
                SELECT id, created_at, 12, trial, restore_id FROM new_hold;
                DROP TABLE new_hold; PRAGMA user_version=12;""")
        original = path.read_bytes()
        info.update(schema_version=12, source_schema=12, sha256=sha256(original).hexdigest())
        (self.archive / "manifest.json").write_text(json.dumps(info))
        self.assertEqual(verify(self.archive), info)
        result = restore(self.archive, self.restored.root, self.loc.root)
        self.assertTrue(result["blocked"])
        self.assertEqual(path.read_bytes(), original)
        with read_database(self.restored.database) as db:
            current = Feedback(db, self.owner).current("First")
            assert current
            self.assertEqual(current["reason"], "style")
            self.assertIsNone(current["custom_reason"])
            self.assertEqual(
                db.execute("SELECT source_schema FROM recovery_hold").fetchone()[0], 12
            )

    def test_custom_reason_and_open_reply_survive_backup(self) -> None:
        self.add("Miss")
        self.rate("Miss", "no")
        card = self.feedback.card("Miss")
        self.feedback.bind(card, 23, 305)
        self.feedback.bind_prompt(card, 23, 306)
        process_reason(self.db, 23, 90, self.owner, 306, "Слишком шумно")
        revised = self.feedback.card("Miss")
        self.feedback.bind(revised, 23, 308)
        self.feedback.bind_prompt(revised, 23, 309)
        result = self.copy()
        self.assertNotIn("Слишком шумно", (self.archive / "manifest.json").read_text())
        confirm(self.restored.database, "test", str(result["restore_id"]), [])
        with open_database(self.restored.database) as db:
            current = Feedback(db, self.owner).current("Miss")
            assert current
            self.assertEqual(current["custom_reason"], "Слишком шумно")
            self.assertIsNotNone(process_reason(db, 23, 91, self.owner, 309, "Плохой звук"))
            self.assertEqual(db.execute("SELECT count(*) FROM feedback_reasons").fetchone()[0], 2)

    def test_wal_v11_snapshot_does_not_migrate_source_or_copy_credentials(self) -> None:
        remove_telegram_changes(self.db)
        self.db.execute("DROP TABLE recovery_hold")
        self.db.execute("PRAGMA user_version=11")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA wal_autocheckpoint=0")
        self.store.save("first", example())
        (self.data / "runtime.toml").write_text("delivery_enabled = true")
        (self.home / "telegram.json").write_text("SECRET")
        (self.home / "chrome").mkdir()
        (self.home / "chrome" / "cookies").write_text("SECRET")
        (self.data / "artifacts" / "unregistered").write_text("SECRET")
        (self.home / "reels.sqlite3").write_text("SECRET")
        result = self.copy()
        self.assertEqual(self.db.execute("PRAGMA user_version").fetchone()[0], 11)
        self.assertEqual(verify(self.archive)["source_schema"], 11)
        self.assertEqual(result["files"], 7)
        self.assertEqual(result["jobs"], {"pending": 1})
        self.assertFalse((self.restored.root / "reels.sqlite3").exists())
        self.assertFalse(self.restored.config.exists())
        for root in (self.archive, self.restored.root):
            self.assertTrue(is_private(root, directory=True))
            for path in root.rglob("*"):
                if path.is_file():
                    self.assertNotIn(b"SECRET", path.read_bytes())
                    self.assertTrue(is_private(path))
        with self.assertRaises(ValueError), open_database(self.archive / "snapshot.sqlite3"):
            self.fail("Открыт архив для записи")
        with self.assertRaises(ValueError):
            backup(self.restored, self.base / "second")

    def test_deleted_ignored_but_interrupted_cleanup_refused(self) -> None:
        self.add("Old")
        self.db.execute("UPDATE captures SET keep_until='2020-01-01'")
        self.db.execute("UPDATE media_features SET files_state='deleting'")
        with self.assertRaisesRegex(ValueError, "очистка"):
            backup(self.loc, self.archive)
        self.assertFalse(self.archive.exists())
        self.assertEqual(cleanup(self.queue, self.store.folder, 1, apply=True)["deleted"], 1)
        result = self.copy()
        self.assertEqual(result["files"], 0)
        self.assertEqual(result["captures"], 1)

    def test_corruption_blocks_publication_and_unlock(self) -> None:
        key = self.add("Video")
        source = self.store.folder / key / "1.jpg"
        original = source.read_bytes()
        source.unlink()
        with self.assertRaises(ValueError):
            backup(self.loc, self.archive)
        self.assertFalse(self.archive.exists())
        source.write_bytes(original)
        source.chmod(0o600)
        backup(self.loc, self.archive)
        frame = self.archive / "artifacts" / key / "1.jpg"
        for damage in ("missing", "same_size", "symlink"):
            frame.unlink()
            if damage == "same_size":
                frame.write_bytes(b"X" * len(original))
            if damage == "symlink":
                frame.symlink_to(source)
            with self.assertRaises(ValueError):
                restore(self.archive, self.restored.root, self.loc.root)
            self.assertFalse(self.restored.root.exists())
            frame.unlink(missing_ok=True)
            frame.write_bytes(original)
        result = restore(self.archive, self.restored.root, self.loc.root)
        (self.restored.data / "artifacts" / key / "video.webm").unlink()
        with self.assertRaises(ValueError):
            confirm(self.restored.database, "test", str(result["restore_id"]), [])
        with self.assertRaises(ValueError), open_database(self.restored.database):
            self.fail("Снята блокировка повреждённой копии")
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(verify(self.archive)["files"], 7)

    def test_missing_file_after_activation_isolated_from_next_job(self) -> None:
        self.store.save("a", example("a", "One"))
        self.store.save("b", example("b", "Two"))
        result = self.copy()
        confirm(self.restored.database, "test", str(result["restore_id"]), [])
        with open_database(self.restored.database) as db:
            queue = JobQueue(db)
            key = queue.get(1).spec.inputs["capture"]
            folder = self.restored.data / "artifacts"
            (folder / key / "2.jpg").unlink()
            self.assertEqual(run_jobs(queue, folder, "media", 1), {"needs_capture": 1})
            self.assertEqual(queue.get(1).state, "needs_capture")
            following = queue.claim("media", lease_seconds=60)
            assert following
            self.assertEqual(following.job_id, 2)

    def test_manifest_and_database_checked_before_restoring(self) -> None:
        self.add("Reel")
        backup(self.loc, self.archive)
        meta = self.archive / "manifest.json"
        original = meta.read_bytes()
        for value in (
            b"{",
            b"[]",
            original.replace(b'"files": 7', b'"files": 0'),
            original.replace(b'"captures": 1', b'"captures": true'),
            original.replace(b'"captures": 1', b'"captures": 0, "captures": 1'),
        ):
            meta.write_bytes(value)
            with self.assertRaises(ValueError):
                verify(self.archive)
        meta.write_bytes(original)
        db_path = self.archive / "snapshot.sqlite3"
        with closing(sqlite3.connect(db_path, autocommit=True)) as db:
            db.execute("UPDATE shows SET caption='changed'")
        with self.assertRaisesRegex(ValueError, "сумма"):
            restore(self.archive, self.restored.root, self.loc.root)
        self.assertFalse(self.restored.root.exists())

    def test_repeated_restore_new_identity_no_overwrite_no_git_no_nested_copy(self) -> None:
        first = self.copy()
        other = self.base / "other"
        second = restore(self.archive, other, self.loc.root)
        self.assertNotEqual(first["restore_id"], second["restore_id"])
        with self.assertRaises(ValueError):
            confirm(self.restored.database, "test", str(second["restore_id"]), [])
        with self.assertRaises(FileExistsError):
            restore(self.archive, other, self.loc.root)
        with self.assertRaises(FileExistsError):
            backup(self.loc, self.archive)
        (self.base / "git" / ".git").mkdir(parents=True)
        (self.base / "link").symlink_to(self.archive)
        for dest in (
            self.base / "link",
            self.base / "git" / "unsafe",
            self.loc.data / "bad",
            self.archive / "nested",
            Path("relative"),
        ):
            with self.assertRaises(ValueError):
                restore(self.archive, dest, self.loc.root)
        self.assertEqual(verify(self.archive)["files"], 0)

    def test_no_backup_while_workers_busy_and_no_partial_output(self) -> None:
        self.add("Busy")
        for path in (
            self.home / "sender.lock",
            self.data / "collector.active",
            self.data / "runtime-run.lock",
            self.data / "media.lock",
        ):
            with process_lock(path), self.assertRaisesRegex(ValueError, "остановите"):
                backup(self.loc, self.archive)
            self.assertFalse(self.archive.exists())
        with patch("reels.runtime.recovery._copy", side_effect=OSError), self.assertRaises(OSError):
            backup(self.loc, self.archive)
        self.assertFalse(self.archive.exists())
        backup(self.loc, self.archive)
        with patch("reels.runtime.recovery.restore_state", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                restore(self.archive, self.restored.root, self.loc.root)
        self.assertFalse(self.restored.root.exists())
        self.assertEqual(verify(self.archive)["files"], 7)

    def test_interruption_before_publication_and_concurrent_restores(self) -> None:
        self.add("First")
        backup(self.loc, self.archive)
        dest = self.restored.root
        process = get_context("spawn").Process(
            target=_interrupted_restore, args=(self.archive, dest, self.loc.root)
        )
        process.start()
        process.join(15)
        if process.is_alive():
            process.kill()
            process.join()
        self.assertEqual(process.exitcode, 37)
        self.assertFalse(dest.exists())

        def attempt() -> object:
            try:
                return restore(self.archive, dest, self.loc.root)["restore_id"]
            except FileExistsError:
                return None

        with ThreadPoolExecutor(4) as pool:
            calls = [pool.submit(attempt) for _ in range(4)]
        results = [f.result() for f in calls]
        self.assertEqual(results.count(None), 3)
        check = status(self.restored.database, "test")
        self.assertIn(check["restore_id"], results)
        self.assertEqual(check["files"], 7)
        self.assertTrue(check["blocked"])

    def test_extra_files_not_restored_and_sidecar_prevents_use(self) -> None:
        backup(self.loc, self.archive)
        journal = self.archive / "snapshot.sqlite3-wal"
        journal.touch()
        with self.assertRaisesRegex(ValueError, "журнал"):
            verify(self.archive)
        journal.unlink()
        (self.archive / "telegram.json").write_text("SECRET")
        (self.archive / ".DS_Store").touch()
        (self.archive / "artifacts" / "unregistered").write_bytes(b"SECRET")
        restore(self.archive, self.restored.root, self.loc.root)
        self.assertFalse((self.restored.root / "telegram.json").exists())
        self.assertFalse(list((self.restored.data / "artifacts").iterdir()))


class RecoveryCliTests(unittest.TestCase):
    def test_demo_runs_without_network_external_programs_or_real_home(self) -> None:
        with (
            patch.object(sys, "argv", ["reels", "recovery", "demo"]),
            patch("socket.socket", side_effect=AssertionError("Сеть")),
            patch("subprocess.Popen", side_effect=AssertionError("Внешний процесс")),
            patch("reels.runtime.paths.data_root", side_effect=AssertionError("Рабочие данные")),
            redirect_stdout(StringIO()) as output,
        ):
            main()
        result = json.loads(output.getvalue())
        self.assertTrue(result["ok"])
        self.assertEqual(result["deliveries"], {"unknown": 1})
        self.assertTrue(result["missing_detected"])
        self.assertEqual(result["expired"], 1)

    def test_cli_no_settings_working_database_and_explicit_confirmation(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()

        def run(home: str, *args: str, code: int = 0) -> dict[str, object]:
            result = subprocess.run(
                [sys.executable, "-X", "utf8", "-I", "-m", "reels", *args],
                env={"REELS_HOME": str(root / home)},
                cwd=root,
                capture_output=True,
                encoding="utf-8",
                timeout=15,
            )
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertNotIn("Traceback", result.stderr)
            if code:
                self.assertFalse(result.stdout)
                return {}
            data: dict[str, object] = json.loads(result.stdout)
            return data

        run("live", "storage", "init")
        source, target = str(root / "backup"), str(root / "new")
        run("live", "recovery", "backup", "--to", source)
        run("live", "recovery", "verify", "--from", source)
        result = run("live", "recovery", "restore", "--from", source, "--to", target)
        key = str(result["restore_id"])
        self.assertTrue(run("new", "recovery", "status")["blocked"])
        run("new", "recovery", "status", "--rev", code=2)
        run("new", "runtime", "init", code=1)
        run("new", "recovery", "confirm", "--id", key, "--history", code=2)
        run("new", "recovery", "confirm", "--id", key, "--history-checked")
        self.assertFalse(run("new", "recovery", "status")["blocked"])
        self.assertTrue(run("new", "runtime", "init")["created"])
