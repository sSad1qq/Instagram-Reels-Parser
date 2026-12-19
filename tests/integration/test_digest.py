"""Полный путь до журнала отправок. Вымышленные кадры, речь и ответы без сети."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from datetime import date
from importlib.resources import files
from math import sqrt
from threading import Barrier
from unittest.mock import Mock, patch

from reels.adapters.sqlite.cleanup import cleanup
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.digest import daily_digest, saved_digest
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import configure
from reels.adapters.sqlite.runtime import waiting_for_judge
from reels.application.judge import MODEL, Candidate
from reels.application.media import FRAME_VECTOR_SIZE, Segment, Transcript, pack_vector
from reels.domain.digest import Entry, Frames, Selection, select
from reels.runtime.bot import Settings
from reels.runtime.digest import digest
from reels.runtime.judge import run_judge
from reels.runtime.media import run_jobs

from .schema import remove_telegram_changes, with_scene_defaults
from .test_judge import SPEECH, answer
from .test_preferences import PreferenceFixture

DAY = date(2026, 12, 18)
NEXT = date(2026, 12, 19)


def shows(report: dict[str, object]) -> list[int]:
    items = report["items"]
    assert isinstance(items, list)
    return [entry["show"] for entry in items]


class DigestTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.home)}))
        Settings("fake-secret", self.owner, "test").save(self.home / "telegram.json")
        self.add("Example")
        self.rate("Example", "yes")

    def reel(self, code: str, axis: int, *, score: float = 0.8, views: int = 12500) -> str:
        key = self.add(code, caption="Личная подпись")
        # Общая ось задаёт сходство с примером. Остальные различают сюжеты.
        values = [0.0] * FRAME_VECTOR_SIZE
        values[0] = score
        values[axis] = sqrt(1 - score**2)
        self.db.execute(
            "UPDATE media_frames SET vector = ? WHERE capture_id = ?", (pack_vector(values), key)
        )
        self.db.execute(
            "UPDATE shows SET published_at='2026-01-01T10:00:00Z' WHERE reel_code=?", (code,)
        )
        self.db.execute(
            """UPDATE measurements SET value=? WHERE field='views'
               AND show_id=(SELECT show_id FROM captures WHERE id=?)""",
            (views, key),
        )
        return key

    def judge(self, *, model: str = MODEL, reject: str = "", review: str = "") -> None:
        self.select()
        run_jobs(self.queue, self.store.folder, "speech", 50, speech=lambda clip: SPEECH)
        client = Mock()

        def respond(candidate: Candidate, *_: object) -> bytes:
            code = candidate.reel_code
            if code == review:
                return answer(code, decision="на проверку", missing=["Финал"])
            return answer(code, decision="мимо" if code == reject else "подходит")

        client.evaluate.side_effect = respond
        result = run_judge(self.queue, self.owner, self.store.folder, client, limit=50, model=model)
        self.assertLessEqual(
            result.keys(), {"подходит", "мимо", "на проверку", "cached", "no_candidates", "pause"}
        )

    def count(self, table: str) -> int:
        return int(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0])

    def test_english_gate_skips_weak_speech_before_quota_and_keeps_only_approved(self) -> None:
        configure(self.db, self.owner, focus="english-interaction")
        for index, code in enumerate(("Silent", "Thanks", "Other", "Talk", "Unclear"), 1):
            self.reel(code, index)
        self.select()
        line = Segment(300, 1500, "How are you? I'm fine, thank you.")
        results = iter(
            (
                Transcript("no_speech"),
                Transcript("speech", (Segment(0, 100, "Thanks for watching!"),)),
                SPEECH,
                Transcript("speech", (line,)),
                Transcript("speech", (line,)),
            )
        )
        run_jobs(self.queue, self.store.folder, "speech", 5, speech=lambda clip: next(results))
        client = Mock()
        reserve = Mock(return_value=True)

        def respond(candidate: Candidate, *_: object) -> bytes:
            self.assertTrue(candidate.english_only)
            self.assertIsNotNone(candidate.guide)
            if candidate.reel_code == "Unclear":
                return answer(
                    "Unclear",
                    decision="на проверку",
                    interaction="unclear",
                    adult_flirt=False,
                    missing=["Реакция"],
                    quotes=[],
                )
            return answer("Talk", interaction="dialogue", adult_flirt=False, quotes=[asdict(line)])

        client.evaluate.side_effect = respond
        self.assertEqual(waiting_for_judge(self.db), 5)
        result = run_judge(
            self.queue, self.owner, self.store.folder, client, limit=2, reserve_call=reserve
        )
        self.assertEqual(result["insufficient_speech"], 3)
        self.assertEqual((result["подходит"], result["на проверку"]), (1, 1))
        self.assertEqual(reserve.call_count, 2)
        self.assertEqual(client.check_login.call_count, 2)
        self.assertEqual(self.count("judge_calls"), 2)
        self.assertEqual(waiting_for_judge(self.db), 0)
        self.assertIsNone(self.feedback.current("Unclear"))
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [5])
        self.db.execute("UPDATE judgments SET quotes='[]' WHERE decision='подходит'")
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [])
        self.db.execute("UPDATE captures SET keep_until='2020-01-01'")
        self.assertEqual(cleanup(self.queue, self.store.folder, 10, apply=False)["eligible"], 6)

    def test_interaction_verdict_rechecked_before_ranking_and_delivery(self) -> None:
        configure(self.db, self.owner, focus="interaction")
        self.reel("Talk", 1, score=0.8)
        self.reel("Gesture", 2, score=0.79)
        self.reel("Unclear", 3)
        self.select()
        run_jobs(self.queue, self.store.folder, "speech", 3, speech=lambda clip: SPEECH)
        client = Mock()

        def respond(candidate: Candidate, *_: object) -> bytes:
            self.assertIsNotNone(candidate.guide)
            code = candidate.reel_code
            if code == "Unclear":
                return answer(
                    code,
                    decision="на проверку",
                    interaction="unclear",
                    adult_flirt=False,
                    missing=["Ответ собеседника"],
                )
            return answer(
                code,
                interaction="dialogue" if code == "Talk" else "exchange",
                adult_flirt=code == "Gesture",
            )

        client.evaluate.side_effect = respond
        result = run_judge(self.queue, self.owner, self.store.folder, client, limit=3)
        self.assertEqual((result["подходит"], result["на проверку"]), (2, 1))
        self.assertIsNotNone(self.feedback.current("Unclear"))
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [3, 2])
        self.db.execute("UPDATE judgments SET interaction='absent' WHERE adult_flirt=1")
        checked = daily_digest(self.db, self.owner, DAY)
        self.assertEqual(shows(checked), [2])
        self.assertEqual(checked["stale"], 1)
        self.assertEqual(self.count("deliveries"), 0)

    def test_three_cards_after_cleanup_replay_does_not_top_up(self) -> None:
        for i, code in enumerate(("One", "Two", "Three", "No", "Review"), 1):
            self.reel(code, i, views=1000 * i)
        self.judge(reject="No", review="Review")
        self.assertIsNotNone(self.feedback.current("Review"))
        self.db.execute("UPDATE captures SET keep_until='2020-01-01T00:00:00Z'")
        self.assertEqual(cleanup(self.queue, self.store.folder, 10, apply=True)["deleted"], 6)
        before = self.path.read_bytes()
        with read_database(self.path) as db:
            preview = daily_digest(db, self.owner, DAY)
            self.assertEqual(shows(preview), [4, 3, 2])
            self.assertFalse(preview["saved"])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(self.count("deliveries"), 0)
        first = daily_digest(self.db, self.owner, DAY, trial="test", save=True)
        self.assertEqual(shows(first), [4, 3, 2])
        self.assertEqual(first["limit"], 10)
        self.assertEqual(self.count("digest_items"), 3)
        rows = self.db.execute("SELECT * FROM deliveries ORDER BY id").fetchall()
        self.assertEqual([r["reel_code"] for r in rows], ["Three", "Two", "One"])
        for row in rows:
            self.assertEqual((row["state"], row["attempts"]), ("pending", 0))
            self.assertIn("Тест · test", row["card_text"])
            self.assertIn("Просмотры ≈", row["card_text"])
            self.assertIn("Виден результат в первом кадре.", row["card_text"])
        self.reel("Later", 7, score=0.95)
        self.judge()
        with open_database(self.path) as db:
            self.assertEqual(daily_digest(db, self.owner, DAY, limit=1, save=True), first)
            self.assertEqual(shows(daily_digest(db, self.owner, NEXT, save=True)), [7])
        self.assertEqual(self.count("digests"), 2)
        self.assertEqual(self.count("deliveries"), 4)
        self.assertEqual(self.count("delivery_attempts"), 0)

    def test_copy_history_keeps_best_original_and_defers_excess(self) -> None:
        self.reel("Original", 1)
        self.reel("Repost", 1, views=99999)
        self.reel("Separate", 2, score=0.7)
        self.add("TrainingCopy")
        self.judge()
        result = daily_digest(self.db, self.owner, DAY, save=True, limit=1)
        self.assertEqual(shows(result), [3])
        self.assertEqual(result["copies"], [{"show": 2, "of": 3}, {"show": 5, "of": 1}])
        self.assertEqual(self.count("judgments"), 4)
        self.assertEqual(self.count("deliveries"), 1)
        self.reel("NewCopy", 1)
        self.judge()
        again = daily_digest(self.db, self.owner, NEXT, save=True)
        self.assertEqual(shows(again), [4])
        self.assertEqual(again["copies"], [{"show": 6, "of": 3}])
        self.assertEqual(saved_digest(self.db, self.owner, DAY), result)
        self.assertEqual(self.count("deliveries"), 2)

    def test_pending_manual_review_is_not_a_seen_copy(self) -> None:
        self.reel("Pending", 1)
        self.reel("Chosen", 1)
        self.judge(review="Pending")
        result = daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(shows(result), [3])
        self.assertEqual(result["copies"], [])
        self.assertIsNotNone(self.feedback.current("Pending"))

    def test_missing_or_unreliable_publication_time_preserves_content_order(self) -> None:
        self.reel("First", 1, score=0.83, views=100)
        self.reel("Second", 2, views=10000)
        self.judge()
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [3, 2])
        for value in (None, "2026-01-01", "2026-01-01T14:00:00Z", "2025-01-01T00:00:00Z"):
            self.db.execute("UPDATE shows SET published_at=? WHERE id=3", (value,))
            self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [2, 3])

    def test_current_packet_and_model_can_return_to_an_earlier_version(self) -> None:
        self.reel("Match", 1)
        self.judge()
        first = daily_digest(self.db, self.owner, DAY)
        self.judge(model="other", reject="Match")
        self.assertEqual(daily_digest(self.db, self.owner, DAY), first)
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY, model="other")), [])
        self.db.execute("UPDATE measurements SET value=value+1 WHERE show_id=2")
        changed = daily_digest(self.db, self.owner, DAY)
        self.assertEqual((shows(changed), changed["stale"]), ([], 1))
        self.judge(reject="Match")
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [])
        self.db.execute("UPDATE measurements SET value=value-1 WHERE show_id=2")
        self.assertEqual(daily_digest(self.db, self.owner, DAY), first)
        self.feedback.add("Example", "example", "Исправлено")
        with self.assertRaisesRegex(ValueError, "preferences select"):
            daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(self.count("digests"), 0)
        self.select()
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY)), [])
        self.judge()
        current = daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(shows(current), [2])
        self.assertNotEqual(first["version"], current["version"])
        self.assertEqual(self.speech_count(), 1)
        self.rate("Example", "unsure")
        self.assertEqual(daily_digest(self.db, self.owner, DAY, save=True), current)

    def test_invalid_inputs_and_technical_failures_do_not_open_delivery(self) -> None:
        key = self.reel("Broken", 1)
        self.reel("Fine", 2)
        self.judge()
        for change in (
            "UPDATE shows SET source_url='https://www.instagram.com/reel/Other/' WHERE id=2",
            "UPDATE shows SET caption='Другая подпись' WHERE id=2",
            "UPDATE judgments SET frames='[{}]' WHERE capture_id=:key",
            "UPDATE judgments SET reason='https://example.invalid' WHERE capture_id=:key",
            "UPDATE artifacts SET time_ms=time_ms+10 WHERE capture_id=:key",
            "UPDATE media_frames SET vector=X'0000' WHERE capture_id=:key",
            "UPDATE transcripts SET segments='[{}]' WHERE capture_id=:key",
            "UPDATE jobs SET result_id='superseded' WHERE stage='judge' AND reel_code='Broken'",
            """UPDATE jobs SET result_id=NULL, state='review', reason='Ошибка'
               WHERE stage='judge' AND reel_code='Broken'""",
            "UPDATE jobs SET input_hash=zeroblob(64) WHERE stage='judge' AND reel_code='Broken'",
            """UPDATE judge_calls SET outcome='stale'
               WHERE job_id=(SELECT min(job_id) FROM judgments)""",
        ):
            with self.subTest(sql=change):
                with open_database(self.home / "damaged.sqlite3") as db:
                    self.db.backup(db)
                    self.assertGreater(db.execute(change, {"key": key}).rowcount, 0)
                    self.assertEqual(shows(daily_digest(db, self.owner, DAY)), [3])
        self.assertEqual(self.count("deliveries"), 0)

    def test_owner_bound_delivery_history_and_uncertain_send(self) -> None:
        for i, name in enumerate(("Case", "case", "Manual", "Seen", "Unclear"), 1):
            self.reel(name, i)
        self.reel("Again", 5)
        self.judge()
        outbox = Outbox(self.db, self.owner)
        uncertain = outbox.enqueue(6, "Потеря подтверждения")
        active = outbox.claim(uncertain.id)
        assert active
        outbox.finish(active, "unknown")
        outbox.enqueue(2, "Уже в очереди")
        self.feedback.request_review(4)
        self.rate("Seen", "no", "seen")
        Outbox(self.db, self.owner + 1).enqueue(3, "Другой получатель")
        result = daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(shows(result), [3])
        self.assertEqual(result["copies"], [{"show": 7, "of": 6}])
        self.assertEqual(outbox.get(uncertain.id).state, "unknown")
        self.assertIsNone(saved_digest(self.db, self.owner + 1, DAY))
        self.assertEqual(self.count("delivery_attempts"), 1)
        self.assertEqual(self.count("deliveries"), 4)

    def test_empty_day_is_not_refilled_and_replay_retains_delivery_state(self) -> None:
        self.select()
        result = daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(shows(result), [])
        self.reel("Late", 1)
        self.judge()
        self.assertEqual(daily_digest(self.db, self.owner, DAY, save=True), result)
        self.assertEqual(self.count("deliveries"), 0)
        self.assertEqual(shows(daily_digest(self.db, self.owner, NEXT, save=True)), [2])
        outbox = Outbox(self.db, self.owner)
        active = outbox.claim()
        assert active
        outbox.finish(active, "sent", message_id=53)
        again = daily_digest(self.db, self.owner, NEXT, save=True)
        items = again["items"]
        assert isinstance(items, list)
        self.assertEqual([item["state"] for item in items], ["sent"])
        self.assertEqual(self.count("deliveries"), 1)
        self.assertEqual(self.count("delivery_attempts"), 1)

    def test_failure_after_second_enqueue_rolls_back_everything(self) -> None:
        self.reel("One", 1)
        self.reel("Two", 2)
        self.judge()
        self.db.executescript("""CREATE TEMP TRIGGER fail BEFORE INSERT ON digest_items
            WHEN NEW.position=2 BEGIN SELECT RAISE(ABORT, 'disk'); END;""")
        with self.assertRaises(sqlite3.IntegrityError):
            daily_digest(self.db, self.owner, DAY, save=True)
        for table in ("digests", "digest_items", "deliveries"):
            self.assertEqual(self.count(table), 0)
        self.db.execute("DROP TRIGGER fail")
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY, save=True)), [2, 3])

    def test_owner_can_intervene_between_comparison_and_commit(self) -> None:
        self.reel("One", 1)
        self.reel("Two", 2)
        self.judge()

        def change(entries: list[Entry], seen: dict[int, Frames], limit: int) -> Selection:
            self.assertFalse(self.db.in_transaction)
            with open_database(self.path) as db:
                Feedback(db, self.owner).request_review(2)
                Outbox(db, self.owner).enqueue(3, "Ручной выбор")
            return select(entries, seen, limit)

        with (
            patch("reels.adapters.sqlite.digest.select", side_effect=change),
            self.assertRaisesRegex(ValueError, "база изменилась"),
        ):
            daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(self.count("digests"), 0)
        self.assertEqual(shows(daily_digest(self.db, self.owner, DAY, save=True)), [])
        self.assertEqual(self.count("deliveries"), 1)

    def test_simultaneous_builds_return_the_same_committed_result(self) -> None:
        self.reel("One", 1)
        self.reel("Two", 2)
        self.judge()
        barrier = Barrier(2, timeout=5)

        def together(entries: list[Entry], seen: dict[int, Frames], limit: int) -> Selection:
            barrier.wait()
            return select(entries, seen, limit)

        def build(limit: int) -> dict[str, object]:
            with open_database(self.path) as db:
                return daily_digest(db, self.owner, DAY, save=True, limit=limit)

        with (
            patch("reels.adapters.sqlite.digest.select", side_effect=together),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first, second = pool.map(build, [1, 2])
        self.assertEqual(first, second)
        self.assertEqual(self.count("digests"), 1)
        self.assertEqual(self.count("deliveries"), first["limit"])
        self.assertEqual(self.count("digest_items"), first["limit"])

    def test_two_recipients_can_build_same_day_independently(self) -> None:
        self.reel("One", 1)
        self.judge()
        first = daily_digest(self.db, self.owner, DAY, save=True)
        self.owner = 19
        with self.assertRaisesRegex(ValueError, "preferences select"):
            daily_digest(self.db, self.owner, DAY, save=True)
        self.rate("Example", "yes", owner=self.owner)
        self.judge()
        second = daily_digest(self.db, self.owner, DAY, save=True)
        self.assertEqual(shows(second), shows(first))
        self.assertNotEqual(second["version"], first["version"])
        self.assertEqual(self.count("digests"), 2)
        self.assertEqual(self.count("deliveries"), 2)

    def test_upgrade_v9_keeps_judgment_and_outbox_and_does_not_send(self) -> None:
        self.reel("Manual", 1)
        self.reel("One", 2)
        self.judge()
        Outbox(self.db, self.owner).enqueue(2, "В очереди")
        path = self.home / "nine.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            self.db.backup(old)
            remove_telegram_changes(old)
            old.executescript("""
                DROP TABLE recovery_hold; DROP TABLE runtime_events; DROP TABLE runtime_calls;
                DROP TABLE runtime_sessions; DROP TABLE runtime_schedule;
                DROP TABLE runtime_pressure; DROP TABLE runtime_source_notice;
                DROP TABLE digest_items; DROP TABLE digests;
                DROP VIEW judge_candidates; DROP VIEW evaluation_inputs;
                PRAGMA user_version=9;
            """)
            migration = files("reels.adapters.sqlite").joinpath("009_judge.sql").read_text()
            old.executescript(migration.split("CREATE TABLE judgments")[0])
            tables = [
                t[0] for t in old.execute("SELECT name FROM sqlite_master WHERE type='table'")
            ]
            before = {
                t: old.execute(f"SELECT * FROM {t} ORDER BY rowid").fetchall() for t in tables
            }
        with open_database(path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            for table, rows in before.items():
                self.assertEqual(
                    [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY rowid")],
                    with_scene_defaults(table, rows),
                )
            self.assertEqual(shows(daily_digest(db, self.owner, DAY, save=True)), [3])
        with read_database(path) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM delivery_attempts").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 2)

    def test_cli_no_network_no_personal_text_and_explicit_binding(self) -> None:
        self.reel("PrivateCode", 1)
        self.judge()
        with self.assertRaisesRegex(ValueError, "--trial"):
            digest("build")
        with self.assertRaisesRegex(ValueError, "--trial"):
            digest("build", trial="another")
        with self.assertRaisesRegex(ValueError, "модели"):
            digest("build", trial="test", model="../x")
        with (
            patch("socket.socket", side_effect=AssertionError("Сеть")),
            patch("subprocess.Popen", side_effect=AssertionError("Исполнитель")),
        ):
            self.assertEqual(shows(digest("preview", trial="test")), [2])
            self.assertEqual(self.count("deliveries"), 0)
        for args in (
            ["demo"],
            ["preview", "--trial", "test"],
            ["build", "--trial", "test"],
            ["status", "--trial", "test", "--date", date.today().isoformat()],
        ):
            result = subprocess.run(
                [sys.executable, "-I", "-m", "reels", "digest", *args],
                cwd=self.home,
                env={} if args[0] == "demo" else {"REELS_HOME": str(self.home)},
                encoding="utf-8",
                capture_output=True,
                timeout=10,
                check=True,
            )
            self.assertEqual(result.stderr, "")
            data = json.loads(result.stdout)
            self.assertEqual(data["mode"], "digest-" + args[0])
            if args[0] == "demo":
                self.assertEqual(data["shows"], [2, 3, 4])
            else:
                self.assertEqual(shows(data), [2])
                self.assertEqual(data["saved"], args[0] != "preview")
            for text in ("Личн", "fake-secret", "instagram.com", "PrivateCode", "Виден результат"):
                self.assertNotIn(text, result.stdout)
        self.assertEqual(self.count("deliveries"), 1)
        self.assertEqual(self.count("delivery_attempts"), 0)
        self.assertFalse((self.home / "reels.sqlite3").exists())

    def test_trial_migration_and_preview_do_not_touch_working_database(self) -> None:
        work = self.home / "reels.sqlite3"
        work.write_bytes(b"untouched")
        result = subprocess.run(
            [sys.executable, "-I", "-m", "reels", "storage", "init", "--trial", "test"],
            cwd=self.home,
            env={"REELS_HOME": str(self.home)},
            capture_output=True,
            timeout=10,
            check=True,
        )
        self.assertEqual(json.loads(result.stdout)["schema_version"], 15)
        self.assertFalse(digest("status", trial="test", day=DAY)["saved"])
        self.assertEqual(work.read_bytes(), b"untouched")
