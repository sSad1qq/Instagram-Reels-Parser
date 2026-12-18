"""Весь путь 08 → 10 → речь → 11 на временной SQLite без внешних запросов."""

import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stderr
from dataclasses import asdict
from io import StringIO
from unittest.mock import Mock, patch

from reels.adapters.sqlite.cleanup import cleanup
from reels.adapters.sqlite.control import local_command, process_reason
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.judge import inspect_verdict, judge_status
from reels.adapters.sqlite.media import request_speech
from reels.adapters.telegram.api import Telegram, TemporaryError
from reels.application.control import reply
from reels.application.feedback import Request
from reels.application.judge import MODEL, Candidate, ExecutionError, Paused
from reels.application.media import Segment, Transcript
from reels.runtime.bot import Settings, poll
from reels.runtime.judge import judge, run_judge
from reels.runtime.locks import process_lock
from reels.runtime.media import run_jobs

from .schema import remove_telegram_changes, with_scene_defaults
from .test_preferences import PreferenceFixture

LINE = Segment(300, 720, "Личная реплика")
SPEECH = Transcript("speech", (LINE,))


def answer(code: str = "New", **changes: object) -> bytes:
    data = {
        "reel_code": code,
        "decision": "подходит",
        "reason": "Виден результат в первом кадре.",
        "frames": [{"number": 1, "time_ms": 100}],
        "quotes": [asdict(LINE)],
        "missing": [],
    }
    return json.dumps({**data, **changes}).encode()


class JudgeTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        self.now = 2_000_000_000_000
        self.queue = JobQueue(self.db, clock_ms=lambda: self.now)
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.home)}))
        self.settings = Settings("secret-test-token", self.owner, "test")
        self.settings.save(self.home / "telegram.json")
        self.client = Mock()
        self.client.evaluate.return_value = answer()
        self.add("Good", caption="Личный пример")
        self.add("Bad", 1)
        self.key = self.add("New", caption="Личная подпись")
        self.rate("Good", "yes")
        self.feedback.add("Good", "example", "Личная заметка")
        self.rate("Bad", "no", "style")

    def speak(self, result: Transcript = SPEECH) -> None:
        run_jobs(self.queue, self.store.folder, "speech", 10, speech=lambda clip: result)

    def prepare(self) -> None:
        self.select()
        self.speak()

    def run_batch(
        self,
        *,
        limit: int = 10,
        resume: bool = False,
        show: int | None = None,
        retry: bool = False,
        model: str = MODEL,
    ) -> dict[str, object]:
        return run_judge(
            self.queue,
            self.owner,
            self.store.folder,
            self.client,
            limit=limit,
            resume=resume,
            show=show,
            retry=retry,
            model=model,
        )

    def jobs(self) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM jobs WHERE stage='judge' ORDER BY id").fetchall()

    def test_only_latest_custom_reason_reaches_similar_candidate_and_never_status(self) -> None:
        note = "Заметка о фоне"
        self.feedback.add("Bad", "example", note)
        previous = self.select()["version"]
        for i, reason in enumerate(("Не нравится звук", "Затянутое вступление"), 1):
            card = self.feedback.card("Bad")
            self.feedback.bind(card, 23, 100 + i)
            self.feedback.bind_prompt(card, 23, 200 + i)
            self.update += 1
            result = process_reason(self.db, 23, self.update, self.owner, 200 + i, reason)
            self.assertIsNotNone(result)
            version = self.select()["version"]
            self.assertNotEqual(version, previous)
            previous = version
        self.speak()
        self.assertEqual(self.run_batch()["подходит"], 1)
        candidate = self.client.evaluate.call_args.args[0]
        self.assertNotIn("custom_reason", candidate.examples[0])
        negative = candidate.examples[1]
        self.assertEqual(negative["reason"], "custom")
        self.assertEqual(negative["custom_reason"], "Затянутое вступление")
        self.assertEqual(negative["note"], note)
        self.assertNotIn("Не нравится звук", candidate.payload())
        self.assertNotIn("Затянутое вступление", str(judge_status(self.db, self.owner, 5)))
        self.assertNotIn("Затянутое вступление", self.jobs()[0]["inputs"])
        self.rate("Bad", "no", "seen")
        self.assertEqual(self.select()["negative"], 0)
        self.assertEqual(self.run_batch()["подходит"], 1)
        self.assertNotIn("custom_reason", self.client.evaluate.call_args.args[0].payload())

    def test_scoped_input_chronology_no_secrets_and_cache_after_restart(self) -> None:
        self.db.execute(
            "UPDATE artifacts SET time_ms=100 WHERE capture_id=? AND number=4", (self.key,)
        )
        self.prepare()

        def evaluate(candidate: Candidate, images: tuple[bytes, ...], model: str) -> bytes:
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(model, MODEL)
            self.assertEqual(candidate.reel_code, "New")
            self.assertEqual([f.number for f in candidate.frames], [1, 4, 2, 3, 5, 6])
            self.assertEqual([image[2] for image in images], [1, 4, 2, 3, 5, 6])
            self.assertEqual(candidate.speech.segments, (LINE,))
            self.assertEqual(candidate.caption, "Личная подпись")
            self.assertEqual([i["rating"] for i in candidate.examples], ["yes", "no"])
            self.assertEqual(candidate.examples[0]["note"], "Личная заметка")
            self.assertEqual(candidate.examples[1]["reason"], "style")
            payload = candidate.payload()
            self.assertEqual(
                [(m["field"], m["value"], m["rounded"]) for m in candidate.metrics],
                [("comments", 0, 0), ("views", 12500, 1)],
            )
            for private in (self.key, "instagram.com", "secret-test-token", str(self.data)):
                self.assertNotIn(private, payload)
            return answer()

        self.client.evaluate.side_effect = evaluate
        self.assertEqual(self.run_batch()["подходит"], 1)
        with open_database(self.path) as db:
            report = run_judge(JobQueue(db), self.owner, self.store.folder, self.client)
            self.assertEqual(report["cached"], 1)
            inspect = inspect_verdict(db, self.owner, 3)
            self.assertEqual(inspect["quotes"], [asdict(LINE)])
            self.assertTrue(inspect["current"])
            with self.assertRaises(ValueError):
                inspect_verdict(db, self.owner + 1, 3)
        self.client.check_login.assert_called_once()
        self.client.evaluate.assert_called_once()
        self.assertEqual(len(self.jobs()), 1)
        self.assertEqual(self.jobs()[0]["state"], "done")
        self.assertIsNone(self.db.execute("SELECT * FROM deliveries").fetchone())
        public = str(judge_status(self.db, self.owner, 50)) + self.jobs()[0]["inputs"]
        for private in ("Личн", "secret-test-token", "New", "подпись", "результат"):
            self.assertNotIn(private, public)

    def test_requires_selection_and_completed_matching_speech(self) -> None:
        request_speech(self.queue, 1)
        self.speak()
        self.select()
        self.assertEqual(self.run_batch()["no_candidates"], 1)
        self.speak()
        self.db.execute(
            "UPDATE preference_decisions SET speech_job_id=(SELECT min(job_id) FROM transcripts)"
        )
        self.assertEqual(self.run_batch()["no_candidates"], 1)
        self.client.evaluate.assert_not_called()

    def test_preexisting_transcript_and_uncertainty_go_to_manual_review_once(self) -> None:
        request_speech(self.queue, 3)
        self.speak(Transcript("no_speech"))
        self.select()
        self.client.evaluate.return_value = answer(
            decision="на проверку", quotes=[], missing=["Нужно слышать реплику"]
        )
        self.assertEqual(self.run_batch()["на проверку"], 1)
        self.assertEqual(self.run_batch()["no_candidates"], 1)
        self.assertEqual(self.run_batch(show=3)["cached"], 1)
        self.client.evaluate.assert_called_once()
        self.assertEqual(self.client.evaluate.call_args.args[0].speech.status, "no_speech")
        result = self.feedback.request(Request("reels"))
        assert result.card
        self.assertEqual(result.card.code, "New")
        current = self.feedback.current("New")
        assert current
        self.assertIsNone(current["rating"])
        self.assertEqual(self.speech_count(), 1)
        self.assertIsNone(self.db.execute("SELECT * FROM deliveries").fetchone())

    def test_pause_no_penalty_persists_and_only_probe_can_resume(self) -> None:
        self.add("More")
        self.prepare()
        self.client.evaluate.side_effect = Paused("quota_exhausted")
        self.assertEqual(self.run_batch()["pause"], "quota_exhausted")
        self.assertEqual(self.jobs()[0]["attempts"], 0)
        self.assertEqual(self.jobs()[0]["state"], "pending")
        with open_database(self.path) as db:
            q = JobQueue(db)
            self.assertIsNone(q.claim("judge", lease_seconds=20))
            self.assertEqual(
                run_judge(q, self.owner, self.store.folder, self.client),
                {"pause": "quota_exhausted"},
            )
        self.client.evaluate.assert_called_once()
        self.assertIn(
            "Лимит Codex",
            reply("status", local_command(self.db, "status"), active=False, trial=None),
        )
        self.client.evaluate.side_effect = None
        self.assertEqual(self.run_batch(resume=True), {"подходит": 1, "pause": None})
        self.assertEqual(self.client.evaluate.call_count, 2)
        self.assertEqual(self.jobs()[0]["claim_no"], 2)
        self.assertEqual(self.jobs()[0]["attempts"], 1)
        self.client.evaluate.return_value = answer("More", decision="мимо")
        self.assertEqual(self.run_batch(), {"cached": 1, "мимо": 1, "pause": None})
        self.assertEqual(
            judge_status(self.db, self.owner, 20)["calls"], {"quota_exhausted": 1, "accepted": 2}
        )

    def test_auth_failure_and_bot_notify_once_even_on_uncertain_send(self) -> None:
        self.prepare()
        self.client.check_login.side_effect = Paused("login_required")
        self.assertEqual(self.run_batch()["pause"], "login_required")
        api = Mock(spec=Telegram)
        api.updates.return_value = []
        api.send.side_effect = TemporaryError()
        with redirect_stderr(StringIO()):
            for _ in range(2):
                poll(self.db, api, self.settings, 123, "test", self.data)
                self.assertEqual(self.run_batch(resume=True)["pause"], "login_required")
        self.assertEqual(self.jobs()[0]["attempts"], 0)
        api.send.assert_called_once()
        self.assertEqual(api.send.call_args.args[0], self.owner)
        self.assertIn("вход", api.send.call_args.args[1])
        self.client.evaluate.assert_not_called()
        self.client.check_login.side_effect = None
        self.client.evaluate.side_effect = Paused("quota_exhausted")
        self.run_batch(resume=True)
        api.send.side_effect = None
        poll(self.db, api, self.settings, 123, "test", self.data)
        self.assertEqual(api.send.call_count, 2)
        self.assertIn("Лимит", api.send.call_args.args[1])

    def test_invalid_answers_backoff_and_explicit_recovery(self) -> None:
        self.prepare()
        self.client.evaluate.side_effect = [
            answer("new"),
            answer(frames=[{"number": 7, "time_ms": 100}]),
            ExecutionError(),
        ]
        for label, wait in (("invalid", 30_000), ("invalid", 60_000), ("error", 0)):
            self.assertEqual(self.run_batch()[label], 1)
            self.assertIsNone(self.db.execute("SELECT * FROM judgments").fetchone())
            if wait:
                self.assertEqual(self.run_batch()["pending"], 1)
                self.now += wait
        self.assertEqual(self.run_batch()["review"], 1)
        self.assertIsNone(self.feedback.current("New"))
        self.assertEqual(self.jobs()[0]["attempts"], 3)
        self.client.evaluate.side_effect = None
        self.assertEqual(self.run_batch(show=3, retry=True)["подходит"], 1)

    def test_expired_response_cannot_write_or_enqueue_manual_review(self) -> None:
        self.prepare()

        def slow(*args: object) -> bytes:
            self.now += 181_000
            return answer(decision="на проверку", missing=["Середина"])

        self.client.evaluate.side_effect = slow
        self.assertEqual(self.run_batch()["expired"], 1)
        self.assertIsNone(self.db.execute("SELECT * FROM judgments").fetchone())
        self.assertIsNone(self.feedback.current("New"))
        self.client.evaluate.side_effect = None
        self.assertEqual(self.run_batch()["подходит"], 1)

    def test_edit_while_running_discards_response_and_reuses_speech(self) -> None:
        self.prepare()

        def change(*args: object) -> bytes:
            with open_database(self.path) as other:
                Feedback(other, self.owner).add("Good", "example", "Исправлено")
            return answer()

        self.client.evaluate.side_effect = change
        self.assertEqual(self.run_batch()["stale"], 1)
        self.assertIsNone(self.db.execute("SELECT * FROM judgments").fetchone())
        with self.assertRaisesRegex(ValueError, "preferences select"):
            self.run_batch()
        self.select()
        self.client.evaluate.side_effect = None
        self.assertEqual(self.run_batch()["подходит"], 1)
        self.assertEqual(
            [j["result_id"] for j in self.jobs()], ["superseded", str(self.jobs()[1]["id"])]
        )
        self.assertEqual(self.speech_count(), 1)

    def test_edit_during_login_stops_before_transmitting_private_materials(self) -> None:
        self.prepare()

        def change() -> None:
            with open_database(self.path) as other:
                Feedback(other, self.owner).add("Good", "example", "Исправлено")

        self.client.check_login.side_effect = change
        self.assertEqual(self.run_batch()["stale"], 1)
        self.client.evaluate.assert_not_called()
        self.assertEqual(self.jobs()[0]["attempts"], 0)
        self.assertIsNone(self.db.execute("SELECT * FROM judge_calls").fetchone())

    def test_unrelated_write_does_not_invalidate_packet_but_new_metrics_do(self) -> None:
        self.prepare()

        def unrelated() -> None:
            with open_database(self.path) as other:
                local_command(other, "pause")

        self.client.check_login.side_effect = unrelated
        self.client.evaluate.side_effect = ExecutionError()
        self.assertEqual(self.run_batch()["error"], 1)
        self.client.evaluate.side_effect = None
        self.db.execute("UPDATE measurements SET value=value+1 WHERE show_id=3")
        self.assertEqual(self.run_batch()["подходит"], 1)
        self.assertEqual(self.jobs()[0]["result_id"], "superseded")
        self.assertEqual(self.store.backlog(), 0)
        self.db.execute("UPDATE measurements SET value=value-1 WHERE show_id=3")
        self.assertEqual(self.run_batch()["подходит"], 1)
        self.assertEqual(self.run_batch()["cached"], 1)
        self.assertEqual(self.client.evaluate.call_count, 3)

    def test_unavailable_audio_and_corrupt_transcript_are_not_silence(self) -> None:
        self.select()
        self.speak(Transcript("unavailable"))
        self.db.execute("UPDATE transcripts SET status='speech', segments='not_json'")
        self.assertEqual(self.run_batch()["damaged"], 1)
        self.client.check_login.assert_not_called()
        self.db.execute("UPDATE transcripts SET status='unavailable', segments='[]'")
        self.client.evaluate.return_value = answer(quotes=[])
        self.assertEqual(self.run_batch()["подходит"], 1)
        self.assertEqual(self.client.evaluate.call_args.args[0].speech.status, "unavailable")

    def test_pause_survives_failed_probe_and_requires_explicit_request(self) -> None:
        self.prepare()
        self.client.evaluate.side_effect = Paused("quota_exhausted")
        self.run_batch()
        self.client.evaluate.side_effect = ExecutionError()
        self.assertEqual(self.run_batch(resume=True)["pause"], "quota_exhausted")
        self.now += 30_000
        self.assertEqual(self.run_batch(), {"pause": "quota_exhausted"})
        self.client.evaluate.side_effect = None
        self.assertEqual(self.run_batch(resume=True)["pause"], None)
        self.assertEqual(self.client.evaluate.call_count, 3)

    def test_different_model_or_preference_version_has_separate_result(self) -> None:
        self.prepare()
        self.run_batch()
        self.assertEqual(self.run_batch(model="other")["подходит"], 1)
        self.assertEqual(self.run_batch()["cached"], 1)
        self.feedback.add("Good", "example", "Другой текст")
        self.assertFalse(inspect_verdict(self.db, self.owner, 3)["current"])
        self.select()
        self.assertEqual(self.run_batch()["подходит"], 1)
        self.assertEqual(len(self.jobs()), 3)
        self.assertEqual(self.speech_count(), 1)

    def test_rollback_includes_job_result_review_and_statistics(self) -> None:
        self.prepare()
        self.client.evaluate.return_value = answer(decision="на проверку", missing=["Музыка"])
        self.db.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON judge_calls
            BEGIN SELECT RAISE(ABORT, 'disk'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_batch()
        self.assertIsNone(self.db.execute("SELECT * FROM judgments").fetchone())
        self.assertIsNone(self.feedback.current("New"))
        self.assertEqual(self.jobs()[0]["state"], "running")

    def test_cleanup_protects_waiting_and_damaged_images(self) -> None:
        self.prepare()

        def eligible() -> int:
            return cleanup(self.queue, self.store.folder, 10, apply=False)["eligible"]

        self.assertEqual(eligible(), 2)
        path = self.store.folder / self.key / "4.jpg"
        data = path.read_bytes()
        path.write_bytes(b"X" * len(data))
        self.assertEqual(self.run_batch()["needs_capture"], 1)
        self.client.check_login.assert_not_called()
        self.assertEqual(eligible(), 2)
        path.write_bytes(data)
        self.assertEqual(self.run_batch(show=3, retry=True)["подходит"], 1)
        self.assertEqual(eligible(), 3)
        self.assertEqual(cleanup(self.queue, self.store.folder, 10, apply=True)["deleted"], 3)
        self.assertTrue(inspect_verdict(self.db, self.owner, 3)["current"])
        self.assertEqual(self.run_batch()["no_candidates"], 1)
        self.assertEqual(self.run_batch(show=3)["cached"], 1)
        self.client.evaluate.assert_called_once()

    def test_cli_offline_binding_lock_and_explicit_consent(self) -> None:
        self.prepare()
        with self.assertRaisesRegex(ValueError, "--trial"):
            judge("run", use_codex=True)
        with self.assertRaisesRegex(ValueError, "--use-codex"):
            judge("run", trial="test")
        with process_lock(self.home / "judge.lock"), self.assertRaisesRegex(ValueError, "запущен"):
            judge("run", use_codex=True, trial="test")
        with patch("reels.runtime.judge.Codex", return_value=self.client):
            self.assertEqual(judge("run", trial="test", use_codex=True)["подходит"], 1)
        before = self.path.read_bytes()
        for args in (
            ["demo"],
            ["status", "--trial", "test"],
            ["inspect", "--trial", "test", "--show", "3"],
        ):
            env = {} if args[0] == "demo" else {"REELS_HOME": str(self.home)}
            result = subprocess.run(
                [sys.executable, "-I", "-m", "reels", "judge", *args],
                cwd=self.home,
                env=env,
                encoding="utf-8",
                capture_output=True,
                check=True,
                timeout=10,
            )
            self.assertEqual(json.loads(result.stdout)["mode"], "judge-" + args[0])
            self.assertEqual(result.stderr, "")
            if args[0] != "inspect":
                self.assertNotIn("Личная", result.stdout)
        self.assertEqual(self.path.read_bytes(), before)

    def test_upgrade_v8_with_selected_candidate_and_stage_pause(self) -> None:
        self.prepare()
        path = self.data / "old.sqlite3"
        with closing(sqlite3.connect(path, autocommit=True)) as db:
            self.db.backup(db)
            remove_telegram_changes(db)
            db.executescript("""DROP TABLE recovery_hold;
                DROP TABLE runtime_events; DROP TABLE runtime_calls;
                DROP TABLE runtime_sessions; DROP TABLE runtime_schedule;
                DROP TABLE runtime_pressure; DROP TABLE runtime_source_notice;
                DROP TABLE digest_items; DROP TABLE digests;
                DROP VIEW judge_candidates; DROP VIEW evaluation_inputs; DROP TABLE judge_calls;
                DROP TABLE judgments; ALTER TABLE job_pauses DROP COLUMN notified;
                PRAGMA user_version=8; INSERT INTO job_pauses VALUES ('judge','login_required');""")
            old = db.execute("SELECT * FROM preference_decisions").fetchall()
        with open_database(path) as upgraded:
            self.assertEqual(
                [tuple(r) for r in upgraded.execute("SELECT * FROM preference_decisions")],
                with_scene_defaults("preference_decisions", old),
            )
            self.assertEqual(JobQueue(upgraded).pause_reason("judge"), "login_required")
            result = run_judge(
                JobQueue(upgraded), self.owner, self.store.folder, self.client, resume=True
            )
            self.assertEqual(result["подходит"], 1)
        with read_database(path) as reopened:
            self.assertEqual(inspect_verdict(reopened, self.owner, 3)["decision"], "подходит")
