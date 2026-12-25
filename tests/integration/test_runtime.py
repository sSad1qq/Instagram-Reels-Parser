"""Даты расписания, пределы ресурсов и независимые процессы на временной базе."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, redirect_stderr, redirect_stdout
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from time import monotonic, sleep
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.control import local_command
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.media import save_features
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.runtime import calls, event, next_session, pressure, recent, schedule
from reels.adapters.telegram.api import Telegram, TemporaryError
from reels.application.collector import Limits
from reels.application.judge import Candidate, Paused
from reels.application.media import Features, Transcript
from reels.runtime.bot import Settings, _control_reply
from reels.runtime.cli import main
from reels.runtime.config import Config, Location, Permissions
from reels.runtime.locks import process_lock
from reels.runtime.media import run_jobs
from reels.runtime.pilot import demo
from reels.runtime.scheduler import Busy, activity, status, tick
from reels.runtime.supervisor import worker_loop
from reels.runtime.workers import Worker, collect_session, process_judge

from .schema import remove_telegram_changes, with_scene_defaults
from .test_collector import example
from .test_judge import answer
from .test_preferences import PreferenceFixture, frame

BEFORE = datetime(2026, 12, 18, 18, 30, tzinfo=UTC)
WAKE = BEFORE + timedelta(hours=4)
CONFIG = Config(
    tick_seconds=1,
    collection_enabled=True,
    collect_at=("21:00", "09:30"),
    session_size=2,
    digest_at="22:00",
    daily_calls=1,
    judging_enabled=True,
    media_enabled=True,
)


class RuntimeTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        self.loc = Location(self.home, "test")
        self.loc.initialize()
        self.settings = Settings("123:" + "A" * 36, self.owner, "test")
        self.settings.save(self.home / "telegram.json")

    def tick(self, now: datetime, cfg: Config = CONFIG) -> dict[str, object]:
        return tick(self.loc, cfg, Permissions(), "test", now=now)

    def candidates(self) -> None:
        self.add("Example")
        self.rate("Example", "yes")
        self.add("One")
        self.add("Two")
        self.select()
        run_jobs(
            self.queue, self.store.folder, "speech", 10, speech=lambda clip: Transcript("silence")
        )

    def test_no_retroactive_digest_on_first_start_or_disabled_schedule(self) -> None:
        self.select()
        first = self.tick(BEFORE)
        self.assertIsNone(first["digest_slot"])
        self.assertEqual(first["session"], "2026-12-18T21:00")
        self.assertIsNotNone(next_session(self.db))
        off = self.tick(WAKE, Config())
        self.assertIsNone(next_session(self.db))
        self.assertEqual(off["digest"], "disabled")
        self.assertIsNone(self.tick(WAKE)["digest_slot"])
        self.assertFalse(self.db.execute("SELECT * FROM digests").fetchall())
        self.assertIsNone(self.tick(WAKE)["session"])

    def test_auto_dialogues_skip_digest_saved_by_wizard(self) -> None:
        self.select()
        permissions = Permissions(
            collect=True, adapt_feed=True, use_codex=True, send=True, auto_dialogues=True
        )
        config = replace(CONFIG, delivery_enabled=True)
        result = tick(self.loc, config, permissions, "auto", now=BEFORE + timedelta(hours=1))
        self.assertEqual(result["digest"], "disabled")
        self.assertIsNone(result["digest_slot"])
        self.assertIsNotNone(result["session"])
        self.assertIsNone(self.db.execute("SELECT 1 FROM digests").fetchone())
        self.assertEqual(self.tick(BEFORE + timedelta(hours=1), config)["digest"], "saved")

    def test_reject_mismatches_requires_all_collector_flags_and_explicit_opt_in(self) -> None:
        self.loc.config.write_text('collection_enabled=true\ncollect_at=["09:30"]')

        def invoke(*args: str) -> None:
            with patch.object(sys, "argv", ["reels", "runtime", *args, "--trial", "test"]):
                main()

        flags = ("--collect", "--adapt-feed", "--apply-interests")
        auto = "--reject-mismatches"
        with (
            patch.dict(os.environ, {"REELS_HOME": str(self.home)}),
            patch("reels.runtime.commands.signal.signal"),
            patch("reels.runtime.commands.supervise") as run,
            patch("reels.runtime.commands.worker_loop", return_value="idle") as worker,
            redirect_stderr(StringIO()),
            redirect_stdout(StringIO()),
        ):
            for command in (("run",), ("worker", "collector")):
                for missing in flags:
                    with (
                        self.subTest(command=command, missing=missing),
                        self.assertRaises(SystemExit) as error,
                    ):
                        invoke(*command, *(f for f in flags if f != missing), auto)
                    self.assertEqual(error.exception.code, 1)
            with self.assertRaises(SystemExit) as wrong_worker:
                invoke("worker", "media", *flags, auto)
            self.assertEqual(wrong_worker.exception.code, 1)
            with self.assertRaises(SystemExit) as abbreviated:
                invoke("run", *flags, "--reject")
            self.assertEqual(abbreviated.exception.code, 2)
            run.assert_not_called()
            worker.assert_not_called()
            invoke("run", *flags)
            self.assertFalse(run.call_args.args[1].reject_mismatches)
            invoke("run", *flags, auto)
            expected = Permissions(
                collect=True, adapt_feed=True, apply_interests=True, reject_mismatches=True
            )
            self.assertEqual(run.call_args.args[1], expected)
            invoke("worker", "collector", "--once", *flags, auto)
            self.assertEqual(worker.call_args.args[2], expected)

    @unittest.skipUnless(find_spec("playwright"), "нужна зависимость probe")
    def test_collect_forwards_mismatch_permission_only_with_full_flag(self) -> None:
        flags = ["reels", "collect", "--trial", "test", "--adapt-feed", "--apply-interests"]
        with (
            patch.dict(os.environ, {"REELS_HOME": str(self.home)}),
            patch("reels.runtime.collector.collect") as collect,
            redirect_stderr(StringIO()),
        ):
            with patch.object(sys, "argv", [*flags, "--reject"]), self.assertRaises(SystemExit):
                main()
            collect.assert_not_called()
            for extra in ([], ["--reject-mismatches"]):
                with patch.object(sys, "argv", [*flags, *extra]):
                    main()
                self.assertEqual(collect.call_args.kwargs["reject_mismatches"], bool(extra))
                self.assertTrue(collect.call_args.kwargs["apply_interests"])

    def test_mismatch_status_and_locks_follow_collector_lifetime(self) -> None:
        self.loc.config.write_text('collection_enabled=true\ncollect_at=["09:30"]')
        control = local_command(self.db, "status")
        reports: list[tuple[dict[str, object], str]] = []

        def inspect(*args: object) -> str:
            state = status(self.loc, CONFIG)
            text = _control_reply(self.db, self.data, "status", control, "test", self.owner)
            reports.append((state, text))
            return "idle"

        for enabled in (False, True):
            permissions = Permissions(
                collect=True, adapt_feed=True, apply_interests=True, reject_mismatches=enabled
            )
            with patch("reels.runtime.supervisor.Worker") as worker:
                worker.return_value.step.side_effect = inspect
                self.assertEqual(
                    worker_loop("collector", self.loc, permissions, "test", once=True), "idle"
                )
                self.assertEqual(worker.call_args.kwargs["reject_mismatches"], enabled)
            state, text = reports.pop()
            self.assertTrue(state["apply_interests"])
            self.assertEqual(state["reject_mismatches"], enabled)
            self.assertEqual("«Не интересно»" in text, enabled)
            self.assertEqual("только твои оценки" in text, not enabled)
            self.assertFalse(status(self.loc, CONFIG)["reject_mismatches"])
            started = recent(self.db, 3)[-1]
            self.assertEqual(started["event"], "started")
            self.assertEqual(
                started["counters"],
                {"adapt_feed": 1, "apply_interests": 1, "reject_mismatches": int(enabled)},
            )

    def test_sleep_restart_new_settings_and_empty_day(self) -> None:
        self.tick(BEFORE)
        self.assertEqual(self.tick(WAKE)["digest"], "waiting_preferences")
        self.select()
        saved = self.tick(WAKE)
        self.assertEqual(saved["digest_slot"], "2026-12-18T22:00")
        self.assertEqual(saved["digest"], "saved")
        self.assertEqual(self.tick(WAKE)["digest"], "already_saved")
        self.assertEqual(self.tick(WAKE + timedelta(hours=22))["digest"], "saved")
        changed = replace(CONFIG, digest_at="23:00", digest_limit=1)
        self.assertEqual(self.tick(WAKE + timedelta(hours=22), changed)["digest"], "already_saved")
        self.assertEqual(
            [tuple(r) for r in self.db.execute("SELECT day,size_limit FROM digests ORDER BY id")],
            [("2026-12-18", 10), ("2026-12-19", 10)],
        )
        self.assertFalse(self.db.execute("SELECT * FROM deliveries").fetchall())
        self.assertEqual(self.db.execute("SELECT count(*) FROM runtime_sessions").fetchone()[0], 2)

    def test_concurrent_ticks_share_one_session_and_digest(self) -> None:
        self.select()
        self.tick(BEFORE)
        gate = Barrier(8)

        def invoke(i: int) -> str:
            gate.wait(timeout=10)
            return str(tick(self.loc, CONFIG, Permissions(), str(i), now=WAKE)["digest"])

        with ThreadPoolExecutor(8) as pool:
            outcomes = list(pool.map(invoke, range(8)))
        self.assertIn("saved", outcomes)
        self.assertEqual(self.db.execute("SELECT count(*) FROM digests").fetchone()[0], 1)
        self.assertEqual(self.db.execute("SELECT count(*) FROM runtime_sessions").fetchone()[0], 1)
        self.assertFalse(self.db.execute("SELECT * FROM delivery_attempts").fetchall())

    def test_dst_repeated_hour_and_long_sleep_coalesce_intervals(self) -> None:
        local = datetime(2026, 10, 25, 2, 45, tzinfo=ZoneInfo("Europe/Berlin"))
        for moment in (local, local.replace(fold=1), local - timedelta(minutes=10)):
            slot = schedule(self.db, "collector", moment, ("02:30",))
            self.assertEqual(slot, "2026-10-25T02:30")
        self.assertEqual(
            schedule(self.db, "collector", local + timedelta(days=4), ("02:30",)),
            "2026-10-29T02:30",
        )
        self.assertEqual(self.db.execute("SELECT count(*) FROM runtime_sessions").fetchone()[0], 2)
        with self.assertRaises(ValueError):
            self.tick(BEFORE.replace(tzinfo=None))

    def test_pause_queue_and_progress_survive_reopening(self) -> None:
        self.tick(BEFORE)
        pending = next_session(self.db)
        assert pending
        _, session, size, offset = pending
        store = CollectorStore(self.db, self.data, Limits(queue=1))
        first = iter([example(session, "First")])
        local_command(self.db, "pause")
        self.assertEqual(
            collect_session(store, session, size, offset, first, CONFIG, lambda: True),
            "manual_pause",
        )
        local_command(self.db, "resume")
        self.assertEqual(
            collect_session(store, session, size, offset, first, CONFIG, lambda: True),
            "queue_limit",
        )
        self.assertEqual(status(self.loc, CONFIG)["pressure"], ["queue"])
        self.tick(WAKE)
        with open_database(self.path) as db:
            rest = next_session(db)
            assert rest
            self.assertEqual(rest, (pending[0], session, 2, 1))
            store = CollectorStore(db, self.data, Limits(queue=1))
            queue = JobQueue(db)
            lease = queue.claim("media", lease_seconds=60)
            assert lease
            save_features(
                queue, lease, Features(dict.fromkeys(range(1, 7), frame(0)), None, 1, True)
            )
            outcome = collect_session(
                store, session, 2, 1, iter([example(session, "Second")]), CONFIG, lambda: True
            )
            self.assertEqual(outcome, "completed")
            self.assertIsNone(next_session(db))
        self.assertEqual(
            [tuple(r) for r in self.db.execute("SELECT position,reel_code FROM shows ORDER BY id")],
            [(1, "First"), (2, "Second")],
        )
        self.tick(WAKE)
        self.assertIsNone(next_session(self.db))

    def test_pressure_return_threshold_for_each_resource(self) -> None:
        limits = Limits(queue=10, media_bytes=100)
        self.assertEqual(pressure(self.db, limits, 80, 10, 100), "files")
        self.assertEqual(pressure(self.db, limits, 80, 9, 81), "files")
        self.assertEqual(pressure(self.db, limits, 80, 9, 80), "queue")
        self.assertIsNone(pressure(self.db, limits, 80, 8, 80))
        self.assertIsNone(pressure(self.db, limits, 80, 9, 99))

    def test_oversized_capture_waits_for_space_without_opening_source_again(self) -> None:
        store = CollectorStore(self.db, self.data, Limits(media_bytes=1))
        item = example("run", "Large")
        for source in (iter([item]), iter([])):
            self.assertEqual(
                collect_session(store, "run", 1, 0, source, CONFIG, lambda: True),
                "files_limit",
            )
        self.assertEqual(store.used, 0)
        self.assertFalse(self.db.execute("SELECT * FROM shows").fetchall())
        store = CollectorStore(self.db, self.data, Limits(media_bytes=1000))
        self.assertEqual(
            collect_session(store, "run", 1, 0, iter([item]), CONFIG, lambda: True), "completed"
        )

    def test_expired_job_is_recovered_without_clearing_owner_or_source_pause(self) -> None:
        self.store.save("run", example("run"))
        lease = self.queue.claim("media", lease_seconds=5)
        assert lease
        self.db.execute("UPDATE jobs SET lease_until_ms=0")
        local_command(self.db, "pause")
        self.store.pause("Вход в Instagram. Личные данные не выводить")
        self.assertEqual(self.tick(BEFORE)["expired"], 1)
        self.assertEqual(self.queue.get(lease.job_id).state, "pending")
        result = status(self.loc, CONFIG)
        self.assertTrue(result["manual_pause"])
        self.assertEqual(result["source_pause"], "login_required")
        self.assertNotIn("Личные", str(result))
        self.assertNotIn(self.settings.token, str(result))

    def test_reserved_budget_before_external_call_survives_abrupt_interruption(self) -> None:
        self.candidates()
        executor = Mock()
        executor.evaluate.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            process_judge(
                self.queue, self.store.folder, self.owner, CONFIG, "run", executor, lambda: True
            )
        self.db.execute("UPDATE jobs SET lease_until_ms=0 WHERE state='running'")
        self.tick(BEFORE)
        with open_database(self.path) as db:
            self.assertEqual(
                process_judge(
                    JobQueue(db),
                    self.store.folder,
                    self.owner,
                    CONFIG,
                    "run2",
                    executor,
                    lambda: True,
                ),
                "daily_limit",
            )
        self.assertEqual(executor.evaluate.call_count, 1)
        self.assertFalse(self.db.execute("SELECT * FROM judge_calls").fetchall())

    def test_daily_budget_counts_only_submitted_attempts(self) -> None:
        self.candidates()
        client = Mock()

        def respond(candidate: Candidate, *_: object) -> bytes:
            self.assertFalse(self.db.in_transaction)
            return answer(candidate.reel_code, quotes=[])

        client.evaluate.side_effect = respond

        def judge(cfg: Config) -> str:
            return process_judge(
                self.queue, self.store.folder, self.owner, cfg, "test", client, lambda: True
            )

        self.assertEqual(judge(CONFIG), "processed")
        self.assertEqual(judge(CONFIG), "daily_limit")
        self.assertEqual(judge(replace(CONFIG, daily_calls=2)), "processed")
        self.assertEqual(client.evaluate.call_count, 2)
        self.assertEqual(calls(self.db, datetime.now(CONFIG.zone).date()), 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM judgments").fetchone()[0], 2)

    def test_codex_login_failure_stops_only_judge_without_spending_budget(self) -> None:
        self.candidates()
        client = Mock()
        client.check_login.side_effect = Paused("login_required")
        for _ in range(2):
            self.assertEqual(
                process_judge(
                    self.queue, self.store.folder, self.owner, CONFIG, "run", client, lambda: True
                ),
                "login_required",
            )
        client.check_login.assert_called_once()
        client.evaluate.assert_not_called()
        self.assertEqual(status(self.loc, CONFIG)["calls_today"], 0)
        self.assertEqual(self.tick(BEFORE)["session"], "2026-12-18T21:00")

    def test_cleanup_obeys_lock_retention_and_unselected_work(self) -> None:
        self.add("Good")
        self.rate("Good", "yes")
        self.select()
        self.add("Waiting")
        cfg = replace(CONFIG, cleanup_enabled=True)
        allow = Permissions(apply_cleanup=True)
        self.assertEqual(tick(self.loc, cfg, allow, "run")["cleanup"], "checked")
        self.assertTrue((self.store.folder).exists())
        self.db.execute("UPDATE captures SET keep_until='2020-01-01T00:00:00Z'")
        self.assertEqual(self.tick(BEFORE, cfg)["cleanup"], "disabled")
        with process_lock(self.data / "media.lock"):
            self.assertEqual(tick(self.loc, cfg, allow, "run")["cleanup"], "busy")
        self.assertEqual(len(list(self.store.folder.iterdir())), 2)
        self.assertEqual(tick(self.loc, cfg, allow, "run")["cleanup"], "checked")
        self.assertEqual(
            dict(
                self.db.execute(
                    "SELECT reel_code,files_state FROM captures c "
                    "JOIN media_features f ON c.id=f.capture_id"
                )
            ),
            {"Good": "deleted", "Waiting": "ready"},
        )

    def test_sender_requires_correct_trial_and_unknown_stops_following_card(self) -> None:
        self.add("First")
        self.add("Second")
        box = Outbox(self.db, self.owner)
        first = box.enqueue(1, "Первая")
        second = box.enqueue(2, "Вторая")
        self.loc.config.write_text("delivery_enabled = true")
        with patch.object(Telegram, "send", side_effect=TemporaryError()) as send:

            def attempt(allowed: bool) -> str:
                return worker_loop("sender", self.loc, Permissions(send=allowed), "run", once=True)

            self.assertEqual(attempt(False), "disabled")
            replace(self.settings, trial="other").save(self.home / "telegram.json")
            self.assertEqual(attempt(True), "binding_required")
            send.assert_not_called()
            self.settings.save(self.home / "telegram.json")
            self.assertEqual(attempt(True), "unknown")
            self.assertEqual(attempt(True), "review_required")
            send.assert_called_once()
        self.assertEqual(box.get(first.id).state, "unknown")
        self.assertEqual(box.get(second.id).state, "pending")

    def test_concurrent_worker_refused_and_history_bounded(self) -> None:
        with process_lock(self.data / "runtime-media.lock"), self.assertRaises(Busy):
            worker_loop("media", self.loc, Permissions(), "run", once=True)
        with self.db:
            self.db.execute("BEGIN")
            for i in range(1010):
                event(self.db, "run", "media", "processed", count=i)
            self.db.execute("COMMIT")
        self.assertEqual(len(recent(self.db, 2000)), 1000)
        self.assertEqual(recent(self.db, 1)[0]["counters"], {"count": 1009})

    def test_upgrade_v10_preserves_saved_digest_pending_queue_and_pause(self) -> None:
        self.candidates()
        self.tick(BEFORE)
        self.tick(WAKE)
        self.store.save("pending", example("pending", "Another"))
        local_command(self.db, "pause")
        location = Location(self.home, "upgrade")
        location.data.mkdir()
        path = location.data / "reels.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as db:
            self.db.backup(db)
            remove_telegram_changes(db)
            db.executescript("""
                DROP TABLE recovery_hold; DROP TABLE runtime_events; DROP TABLE runtime_calls;
                DROP TABLE runtime_sessions; DROP TABLE runtime_schedule;
                DROP TABLE runtime_pressure; DROP TABLE runtime_source_notice;
                PRAGMA user_version=10;
            """)
            old = {
                name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall()
                for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
        location.initialize()
        with read_database(path) as upgraded:
            self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], 15)
            for name, rows in old.items():
                self.assertEqual(
                    [tuple(r) for r in upgraded.execute(f"SELECT * FROM {name} ORDER BY rowid")],
                    with_scene_defaults(name, rows),
                    name,
                )
        self.assertTrue(status(location, CONFIG)["manual_pause"])
        self.assertEqual(status(location, CONFIG)["backlog"], 3)
        self.assertEqual(status(location, CONFIG)["waiting_for_judge"], 2)

    def test_worker_stops_on_binding_change_and_preserves_manual_pause(self) -> None:
        worker = Worker("media", self.loc, "run")
        local_command(self.db, "pause")
        self.assertEqual(worker.step(self.db, CONFIG, lambda: True), "idle")
        replace(self.settings, owner=29).save(self.home / "telegram.json")
        self.assertEqual(worker.step(self.db, CONFIG, lambda: True), "binding_changed")
        self.assertTrue(status(self.loc, CONFIG)["manual_pause"])

    def test_waiting_candidates_apply_backpressure_before_next_capture(self) -> None:
        self.candidates()
        store = CollectorStore(self.db, self.data, Limits(queue=2))
        source = iter([example("next", "Third")])
        self.assertEqual(
            collect_session(store, "next", 1, 0, source, CONFIG, lambda: True),
            "queue_limit",
        )
        self.assertEqual(status(self.loc, CONFIG)["waiting_for_judge"], 2)
        client = Mock()
        client.evaluate.return_value = answer("One", quotes=[])
        process_judge(self.queue, store.folder, self.owner, CONFIG, "run", client, lambda: True)
        self.assertEqual(
            collect_session(store, "next", 1, 0, source, CONFIG, lambda: True), "completed"
        )
        self.assertEqual(status(self.loc, CONFIG)["backlog"], 2)

    def test_source_notice_is_sanitized_and_reserved_once_per_pause(self) -> None:
        self.loc.config.write_text("bot_enabled=true")
        self.store.pause("Нужен вход. Секрет")
        with (
            patch.object(Telegram, "identity", return_value=(123, "demo_bot")),
            patch.object(Telegram, "updates", return_value=[]),
            patch.object(Telegram, "send", return_value=7) as send,
        ):
            for _ in range(2):
                worker_loop("bot", self.loc, Permissions(poll=True), "run", once=True)
            send.assert_called_once()
            self.assertNotIn("Секрет", str(send.call_args))
            self.assertIn("Instagram", str(send.call_args))
            self.store.save("resume", example("resume"), resume=True)
            self.store.pause("Лента не меняется")
            worker_loop("bot", self.loc, Permissions(poll=True), "next", once=True)
            self.assertEqual(send.call_count, 2)
            self.assertIn("не меняется", str(send.call_args))

    def test_no_model_call_if_config_changed_before_submission(self) -> None:
        self.candidates()
        client = Mock()
        process_judge(
            self.queue, self.store.folder, self.owner, CONFIG, "run", client, lambda: False
        )
        client.evaluate.assert_not_called()
        self.assertEqual(status(self.loc, CONFIG)["calls_today"], 0)
        self.assertEqual(
            tuple(
                self.db.execute("SELECT state,attempts FROM jobs WHERE stage='judge'").fetchone()
            ),
            ("pending", 0),
        )


class RuntimeCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.env = {"REELS_HOME": str(self.home)}
        self.command = [sys.executable, "-I", "-m", "reels", "runtime"]

    def invoke(self, *args: str, ok: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*self.command, *args],
            cwd=self.home,
            env=self.env,
            check=ok,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )

    def test_isolated_demo_no_programs_network_or_persistent_data(self) -> None:
        with (
            patch.dict(os.environ, self.env),
            patch("socket.socket", side_effect=AssertionError("Сеть")),
            patch("subprocess.Popen", side_effect=AssertionError("Внешняя программа")),
        ):
            result = demo()
        self.assertTrue(result["ok"])
        self.assertEqual(result["days"], ["2026-12-18"])
        self.assertEqual(result["attempts"], 0)
        self.assertEqual(result["cards"], 1)
        self.assertEqual(json.loads(self.invoke("demo").stdout), {"mode": "runtime-demo", **result})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_cli_no_accidental_launch_or_cross_trial(self) -> None:
        trial = ("--trial", "isolated")
        self.invoke("init", *trial)
        loc = Location(self.home, "isolated")
        loc.config.write_text("delivery_enabled = true\nbot_enabled = true\njudging_enabled = true")
        report = json.loads(self.invoke("tick", *trial).stdout)
        self.assertFalse(any(report["active"].values()))
        before = loc.database.read_bytes()
        for worker in ("bot", "collector", "sender", "judge"):
            cmd = self.invoke("worker", worker, "--once", *trial, ok=False)
            self.assertEqual(cmd.returncode, 1)
        self.assertEqual(self.invoke("worker", "sender", "--se", *trial, ok=False).returncode, 2)
        self.assertEqual(self.invoke("status", ok=False).returncode, 1)
        self.assertEqual(json.loads(self.invoke("status", *trial).stdout)["deliveries"], {})
        self.assertEqual(loc.database.read_bytes(), before)
        self.assertFalse((self.home / "reels.sqlite3").exists())

    def test_disable_and_restart_one_process_while_timer_and_other_worker_continue(self) -> None:
        loc = Location(self.home, None)
        loc.initialize()

        # Отдельная пустая база без привязки и без кандидатов.
        def configure(media: bool) -> None:
            temp = self.home / "next.toml"
            temp.write_text(
                "tick_seconds=1\njudging_enabled=true\ndaily_calls=1\n"
                + ("media_enabled=true" if media else "media_enabled=false")
            )
            temp.replace(loc.config)

        ticks = self.home / "ticks.jsonl"

        def wait_for(media: bool, starts: int) -> None:
            until = monotonic() + 15
            while monotonic() < until:
                active = activity(loc.data)
                if active["media"] == media and active["judge"] and active["run"]:
                    # Блокировка берётся до записи started. При выключении сам работник
                    # может выйти раньше, чем таймер прочитает обновлённую настройку.
                    with read_database(loc.database) as db:
                        count = db.execute(
                            "SELECT count(*) FROM runtime_events "
                            "WHERE component='media' AND event='started'"
                        ).fetchone()[0]
                    lines = ticks.read_text().splitlines(keepends=True)
                    if count == starts and lines and lines[-1].endswith("\n"):
                        if json.loads(lines[-1])["enabled"]["media"] == media:
                            return
                if process.poll() is not None:
                    break
                sleep(0.05)
            self.fail(f"Процессы не перешли в ожидаемое состояние: {activity(loc.data)}")

        configure(True)
        with (
            ticks.open("w") as output,
            subprocess.Popen(
                [*self.command, "run", "--use-codex"],
                env=self.env,
                cwd=self.home,
                stdout=output,
                stderr=subprocess.PIPE,
                text=True,
            ) as process,
        ):
            try:
                wait_for(True, 1)
                self.assertEqual(self.invoke("worker", "media", "--once", ok=False).returncode, 3)
                configure(False)
                wait_for(False, 1)
                configure(True)
                wait_for(True, 2)
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    _, err = process.communicate(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise
        self.assertEqual(process.returncode, 130, err)
        self.assertNotIn("Traceback", err)
        self.assertGreaterEqual(ticks.read_text().count("runtime-tick"), 3)
        self.assertFalse(any(activity(loc.data).values()))
        with read_database(loc.database) as db:
            rows = dict(
                db.execute(
                    "SELECT component,count(*) FROM runtime_events WHERE event='started' "
                    "GROUP BY component"
                )
            )
            self.assertEqual(rows, {"media": 2, "judge": 1, "run": 1})
            self.assertEqual(db.execute("SELECT count(*) FROM runtime_calls").fetchone()[0], 0)
