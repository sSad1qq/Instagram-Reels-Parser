"""Адаптация ленты на исправляемых оценках. Настоящие сети и модель не нужны."""

import sqlite3
import unittest
from dataclasses import replace
from importlib.util import find_spec
from math import sqrt
from unittest.mock import Mock, patch

from reels.adapters.sqlite.control import process_choice, process_request
from reels.adapters.sqlite.events import event
from reels.adapters.sqlite.feed import feed_status
from reels.adapters.sqlite.media import save_scene
from reels.adapters.sqlite.preferences import configure, current_version, load_policy
from reels.adapters.telegram.api import Update
from reels.application.collector import AdaptivePreview, Capture, PreviewUnavailable
from reels.application.feedback import Choice, Request
from reels.application.probe import Card, Sample
from reels.domain.feed import FeedPolicy, FeedResult, clip_limit
from reels.domain.preferences import Example, Signature
from reels.runtime.bot import Settings, poll
from reels.runtime.config import Config, Location
from reels.runtime.locks import process_lock

from .test_collector import example
from .test_preferences import PreferenceFixture
from .test_scenes import scene


def policy() -> FeedPolicy:
    return FeedPolicy(
        1,
        [
            Example(str(i), i < 3, Signature((), None, (1.0, 0.0) if i < 3 else (0.0, 1.0)))
            for i in range(6)
        ],
    )


class PolicyTests(unittest.TestCase):
    def test_strong_borderline_exploration_and_missing_scene(self) -> None:
        plan = policy()
        self.assertEqual(plan.choose(None), "fallback")
        self.assertEqual(plan.choose((1.0, 0.0)), "match")
        self.assertEqual(plan.choose((0.69, sqrt(1 - 0.69**2))), "normal")
        self.assertEqual(
            [plan.choose((0.0, 1.0)) for _ in range(6)], ["skip"] * 4 + ["explore", "skip"]
        )
        self.assertEqual(clip_limit("explore", 30), 8)
        self.assertEqual(clip_limit("normal", 30), 15)
        self.assertEqual(clip_limit("match", 30), 30)
        self.assertEqual(clip_limit("normal", 2), 2)
        plan.examples.pop()
        self.assertEqual(plan.choose((0.0, 1.0)), "fallback")

    def test_double_margin_only_after_poor_results(self) -> None:
        plan = policy()
        borderline = (0.72, sqrt(1 - 0.72**2))
        self.assertEqual(plan.choose(borderline), "match")
        plan.cautious = True
        self.assertEqual(plan.choose(borderline), "normal")
        self.assertEqual(plan.choose((1.0, 0.0)), "match")


class FeedTests(PreferenceFixture):
    def test_review_feed_is_explicit_scoped_and_limited_to_one(self) -> None:
        rule = configure(self.db, self.owner, focus="english-interaction")
        self.add("Regular")
        for i in range(5):
            name = f"Collected{i}"
            self.add(name)
            event(self.db, name, "feed", "normal", rule_id=rule, position=1, elapsed_ms=12000)
        self.rate("Collected4", "yes")
        self.assertEqual(feed_status(self.db, self.owner, 50)["available"], 4)
        self.assertIsNone(self.feedback.current("Collected3"))
        self.assertIsNone(Update(10, 8, "/review feed").command(self.owner, "bot"))
        request = Update(11, self.owner, "/review feed").command(self.owner, "bot")
        assert isinstance(request, Request)
        self.assertEqual(request.action, "feed")
        foreign = process_request(self.db, 23, 12, 8, request)
        assert foreign
        self.assertIsNone(foreign.card)
        result = process_request(self.db, 23, 13, self.owner, request)
        assert result and result.card
        self.assertFalse(result.card.in_review)
        self.assertEqual(result.card.code, "Collected3")
        self.assertIsNone(process_request(self.db, 23, 13, self.owner, request))
        self.assertEqual(feed_status(self.db, self.owner, 50)["available"], 3)
        self.assertIsNone(self.feedback.current("Regular"))
        self.assertIsNone(self.feedback.current("Collected0"))
        self.assertEqual(len(load_policy(self.db, self.owner).examples), 1)
        self.feedback.bind(result.card, 23, 40)
        self.feedback.add("Later", "example")
        answer = process_choice(self.db, 23, 14, self.owner, 40, Choice(result.card.key, "yes"))
        assert answer
        self.assertIsNone(answer.next_after)
        self.assertEqual(len(load_policy(self.db, self.owner).examples), 2)
        self.assertIsNone(self.db.execute("SELECT 1 FROM deliveries").fetchone())
        api = Mock()
        api.updates.return_value = [Update(15, self.owner, "/review feed")]
        api.send_video.return_value = 41
        with patch("reels.runtime.bot.video_for_card", return_value=b"video"):
            poll(self.db, api, Settings("test", self.owner, "test"), 23, "bot", self.data)
        api.send_video.assert_called_once()
        self.assertEqual(api.send_video.call_args.args[2].code, "Collected2")
        self.assertIsNone(self.db.execute("SELECT 1 FROM active_reviews").fetchone())

    def test_status_distinguishes_schedule_from_open_browser(self) -> None:
        rule = configure(self.db, self.owner, focus="english-interaction")
        capture = Capture(Sample(1, None, "пропуск"), feed=FeedResult(rule, "skip", 900))
        self.store.save("seen", capture)
        api = Mock()
        api.updates.return_value = [Update(1, self.owner, "/status")]
        settings = Settings("test", self.owner, "test")
        with (
            process_lock(self.data / "runtime-run.lock"),
            process_lock(self.data / "runtime-collector.lock"),
            process_lock(self.data / "adaptive-feed.lock"),
        ):
            poll(self.db, api, settings, 23, "bot", self.data)
        text = api.send.call_args.args[1]
        self.assertIn("по расписанию включён", text)
        self.assertIn("Настройка ленты по оценкам включена", text)
        self.assertIn("/review feed", text)
        self.assertNotIn("не запущен", text)

    def test_reads_fresh_votes_without_select_and_respects_scope(self) -> None:
        with self.assertRaises(PreviewUnavailable):
            load_policy(self.db, self.owner)
        configure(self.db, self.owner, focus="english-interaction")
        for i in range(3):
            for name, value, rating in (("Good", 1, "yes"), ("Bad", 0, "no")):
                code = f"{name}{i}"
                save_scene(self.db, self.add(code), scene(value))
                self.rate(code, rating)
        self.rate("Good0", "no", owner=8)
        before = load_policy(self.db, self.owner)
        vec = before.examples[0].signature.scene
        self.assertEqual(before.choose(vec), "match")
        self.rate("Good0", "no", "seen")
        changed = load_policy(self.db, self.owner)
        self.assertEqual(changed.rule_id, before.rule_id)
        self.assertIsNone(current_version(self.db, self.owner))
        self.assertEqual(changed.choose(vec), "fallback")
        self.rate("Good0", "yes")
        self.assertEqual(load_policy(self.db, self.owner).choose(vec), "match")
        item = self.db.execute(
            "SELECT id FROM feedback_items WHERE recipient_id=? AND reel_code='Good0'",
            (self.owner,),
        ).fetchone()[0]
        configure(self.db, self.owner, exclude=item)
        self.assertEqual(load_policy(self.db, self.owner).choose(vec), "fallback")

    def test_history_crosses_short_batches_and_is_atomic(self) -> None:
        version = configure(self.db, self.owner, focus="english-interaction")
        for i in range(4):
            run = "first" if i < 3 else "second"
            capture = Capture(
                Sample(i % 3 + 1, None, "пропуск"), feed=FeedResult(version, "skip", 230)
            )
            self.store.save(run, capture)
            self.store.save(run, capture)
        loaded = load_policy(self.db, self.owner)
        self.assertEqual(loaded.skipped, 4)
        loaded.examples = policy().examples
        self.assertEqual(loaded.choose((0.0, 1.0)), "explore")
        self.store.save(
            "third", Capture(Sample(1, None, "нет речи"), feed=FeedResult(version, "explore", 3000))
        )
        self.assertEqual(load_policy(self.db, self.owner).skipped, 0)
        self.assertEqual(feed_status(self.db, self.owner, 50)["actions"], {"skip": 4, "explore": 1})
        self.assertEqual(feed_status(self.db, 8, 50)["shows"], 0)
        self.db.execute("""CREATE TEMP TRIGGER fail BEFORE INSERT ON runtime_events
                         BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.save("broken", capture)
        self.assertIsNone(
            self.db.execute("SELECT id FROM shows WHERE session_id='broken'").fetchone()
        )

    def test_strategy_uses_owner_feedback_not_its_own_predictions(self) -> None:
        version = configure(self.db, self.owner, focus="english-interaction")
        for i in range(4):
            name = f"Match{i}"
            capture = replace(
                example(name, name), feed=FeedResult(version, "match", 32000, "end", 1500)
            )
            self.store.save(name, capture)
            self.store.save(name, capture)
            self.rate(name, "yes", owner=8)
        status = feed_status(self.db, self.owner, 50)
        self.assertEqual((status["shows"], status["end_observed"], status["positive"]), (4, 4, 0))
        for i in range(4):
            self.rate(f"Match{i}", "no" if i else "yes")
        self.assertTrue(load_policy(self.db, self.owner).cautious)
        self.rate("Match1", "yes")
        self.assertFalse(load_policy(self.db, self.owner).cautious)
        self.rate("Match2", "no", "views")
        self.assertEqual(feed_status(self.db, self.owner, 50)["negative"], 1)
        self.assertEqual(feed_status(self.db, self.owner, 2)["shows"], 2)
        self.assertIsNone(self.db.execute("SELECT 1 FROM deliveries").fetchone())

    @unittest.skipUnless(find_spec("playwright"), "нужна зависимость probe")
    def test_manual_review_ignores_previous_speech_filter(self) -> None:
        from reels.runtime.workers import Worker

        configure(self.db, self.owner, focus="english-interaction")
        worker = Worker("collector", Location(self.home, "test"), "run")
        config = Config(collect_at=("10:00",), manual_review=True)
        self.db.execute(
            "INSERT INTO runtime_schedule "
            "VALUES('collector','test','2026-01-01','2026-01-01T10:00')"
        )
        self.db.execute("INSERT INTO runtime_sessions VALUES('2026-01-01T10:00','manual',1)")
        with (
            patch("reels.runtime.collector.feed_preview") as preview,
            patch("reels.adapters.instagram.collector.instagram") as source,
        ):
            source.return_value = (Capture(Sample(i, None, "пропуск")) for i in [1])
            self.assertEqual(worker.step(self.db, config, lambda: True), "completed")
            self.assertIsNone(source.call_args.kwargs["preview"])
            preview.assert_not_called()

    @unittest.skipUnless(find_spec("playwright") and find_spec("numpy"), "нужны probe и media")
    def test_worker_honors_pause_and_reads_policy_for_scheduled_batch(self) -> None:
        from reels.runtime.workers import Worker

        configure(self.db, self.owner, focus="english-interaction")
        Settings("token", self.owner, "test").save(self.home / "telegram.json")
        worker = Worker("collector", Location(self.home, "test"), "run", adapt_feed=True)
        config = Config(collect_at=("10:00",))
        self.db.execute(
            "INSERT INTO runtime_schedule "
            "VALUES('collector','test','2026-01-01','2026-01-01T10:00')"
        )
        self.db.execute("INSERT INTO runtime_sessions VALUES('2026-01-01T10:00','batch',3)")
        self.db.execute(
            "INSERT INTO shows(session_id,position,skip_reason) VALUES('batch',1,'пропуск')"
        )
        self.store.pause("проверить вход")
        with (
            patch("reels.adapters.media.preview.load_model"),
            patch("reels.adapters.instagram.collector.instagram") as source,
        ):
            self.assertEqual(worker.step(self.db, config, lambda: True), "source_paused")
            source.assert_not_called()
            self.db.execute("DELETE FROM collector_pause")
            source.return_value = (
                Capture(Sample(i, None, "пропуск"), feed=FeedResult(1, "skip", 90)) for i in [1, 2]
            )
            self.assertEqual(worker.step(self.db, config, lambda: True), "completed")
            self.assertIsInstance(source.call_args.kwargs["preview"], AdaptivePreview)
            self.assertEqual(worker.step(self.db, config, lambda: True), "idle")
            source.assert_called_once()
            self.assertEqual(feed_status(self.db, self.owner, 50)["shows"], 2)


@unittest.skipUnless(find_spec("playwright"), "нужна зависимость probe")
class AdaptiveBrowserTests(unittest.TestCase):
    def test_decisions_gate_recording_and_wait_only_after_confirmed_capture(self) -> None:
        from reels.adapters.instagram import collector
        from reels.adapters.instagram.feed import Snapshot

        snap = Snapshot(Card(7, "Ab11", "", ("user",)), {"clip": {}, "sourceId": "s"})
        vector = Mock(return_value=(1.0, 0.0))
        preview = AdaptivePreview(policy(), vector, Mock())
        page, context = Mock(), Mock()

        def run(*, known: bool = False) -> Capture:
            return next(
                collector.from_browser(
                    context,
                    "first",
                    code=None,
                    extended=False,
                    seconds=30,
                    known=lambda _: known,
                    preview=preview,
                )
            )

        with (
            patch.object(collector, "open_page", return_value=page),
            patch.object(collector, "wait_card", return_value=snap) as wait,
            patch.object(collector, "read", return_value=snap) as current,
            patch.object(collector, "_speech", return_value=None) as speech,
            patch.object(collector, "record", return_value=example()) as record,
            patch.object(collector, "watch_tail", return_value=("end", 2000)) as tail,
        ):
            self.assertIsNone(run(known=True).sample.observation)
            wait.return_value = replace(snap, card=replace(snap.card, ai_label="AI content"))
            self.assertIsNone(run().sample.observation)
            vector.assert_not_called()
            wait.return_value = snap
            current.return_value = replace(snap, data={"sourceId": "other"})
            self.assertIsNone(run().sample.observation)
            current.return_value = snap
            vector.return_value = (0.0, 1.0)
            for _ in range(4):
                self.assertIsNone(run().sample.observation)
            speech.assert_not_called()
            record.assert_not_called()
            run()
            self.assertEqual(record.call_args.args[-1], 8)
            self.assertTrue(speech.call_args.kwargs["brief"])
            vector.return_value = (1.0, 0.0)
            speech.return_value = "нет речи"
            self.assertIsNone(run().sample.observation)
            speech.return_value = None
            record.return_value = Capture(Sample(1, None, "смена карточки"))
            run()
            tail.assert_not_called()
            record.return_value = example()
            result = run()
            self.assertEqual(record.call_args.args[-1], 30)
            tail.assert_called_once_with(page, snap, max_seconds=15)
            assert result.feed
            self.assertEqual(
                (result.feed.action, result.feed.tail, result.feed.tail_ms), ("match", "end", 2000)
            )
            context.new_page.assert_not_called()
