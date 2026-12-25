"""Автоматические проверки и доставка диалогов на временной базе без сети."""

from collections.abc import Callable
from dataclasses import asdict
from importlib.util import find_spec
from pathlib import Path
from unittest import skipUnless
from unittest.mock import Mock, patch

from reels.adapters.sqlite.control import local_command, process_choice
from reels.adapters.sqlite.events import event
from reels.adapters.sqlite.interests import Interests
from reels.adapters.sqlite.misses import next_miss
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import configure
from reels.adapters.sqlite.runtime import waiting_for_judge
from reels.adapters.telegram.api import Telegram, TemporaryError
from reels.adapters.telegram.feedback import parse_choice
from reels.application.judge import Candidate
from reels.application.media import FRAME_VECTOR_SIZE, Segment, Transcript, pack_vector
from reels.runtime.bot import Settings
from reels.runtime.config import Config, Location
from reels.runtime.judge import run_judge
from reels.runtime.media import run_jobs
from reels.runtime.workers import Worker, _deliver, process_judge

from .test_judge import answer
from .test_preferences import PreferenceFixture

LINE = Segment(300, 1500, "How are you? I'm fine, thank you.")
CONVERSATION = (
    Segment(100, 900, "Want to come up for more than coffee?"),
    Segment(950, 1600, "I hoped you would ask."),
)


class AutoDialoguesTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        self.reject_mismatches = False
        self.add("Example")
        self.rate("Example", "yes")
        self.rule = configure(self.db, self.owner, focus="english-interaction")
        self.settings = Settings("23:" + "x" * 24, self.owner, "test")
        self.client = Mock()
        self.client.evaluate.side_effect = self.verdict
        self.post = self.enterContext(patch.object(Telegram, "_post"))
        self.post.return_value = {"message_id": 41, "chat": {"id": self.owner, "type": "private"}}
        self.enterContext(patch("reels.runtime.sender.video_for_card", return_value=b"video"))

    def reel(self, code: str, rule: int | None = None) -> int:
        key = self.add(code)
        show = int(self.db.execute("SELECT show_id FROM captures WHERE id=?", (key,)).fetchone()[0])
        # Общая ось даёт сходство с примером, остальные различают ролики.
        values = [0.0] * FRAME_VECTOR_SIZE
        values[0], values[show] = 0.8, 0.6
        self.db.execute(
            "UPDATE media_frames SET vector=? WHERE capture_id=?", (pack_vector(values), key)
        )
        if rule is not None:
            event(self.db, code, "feed", "match", rule_id=rule, position=1, elapsed_ms=30000)
        return show

    def prepare(self, *codes: str, lines: tuple[Segment, ...] = (LINE,)) -> None:
        for code in codes:
            self.reel(code, self.rule)
        self.select()
        speech = Transcript("speech", lines)
        run_jobs(self.queue, self.store.folder, "speech", 50, speech=lambda clip: speech)

    def verdict(self, candidate: Candidate, *_: object) -> bytes:
        self.assertTrue(candidate.english_only)
        code = candidate.reel_code
        decision, interaction = {
            "Gesture": ("подходит", "exchange"),
            "No": ("мимо", "absent"),
            "Unclear": ("на проверку", "unclear"),
        }.get(code, ("подходит", "dialogue"))
        return answer(
            code,
            decision=decision,
            interaction=interaction,
            adult_flirt=False,
            quotes=[asdict(LINE)],
            missing=["Реакция"] if code == "Unclear" else [],
        )

    def judge(self) -> str:
        return process_judge(
            self.queue,
            self.store.folder,
            self.owner,
            Config(daily_calls=10),
            "test",
            self.client,
            lambda: True,
            auto_dialogues=True,
            reject_mismatches=self.reject_mismatches,
        )

    def deliver(self) -> str:
        return _deliver(self.db, self.settings, self.store.folder, auto_dialogues=True)

    def judge_innuendo(self, **fields: object) -> None:
        self.rule = configure(self.db, self.owner, focus="english-innuendo")
        self.prepare("Talk", lines=CONVERSATION)
        fields.setdefault("interaction", "dialogue")
        self.client.evaluate.side_effect = None
        self.client.evaluate.return_value = answer(
            "Talk", quotes=[asdict(line) for line in CONVERSATION], **fields
        )
        self.judge()
        self.client.evaluate.assert_called_once()
        candidate = self.client.evaluate.call_args.args[0]
        self.assertTrue(candidate.english_only)
        self.assertTrue(candidate.require_innuendo)

    def assert_no_delivery(self) -> None:
        self.assertEqual(self.deliver(), "idle")
        self.assertIsNone(self.db.execute("SELECT id FROM deliveries").fetchone())
        self.post.assert_not_called()

    def assert_invalid_approval(self, **fields: object) -> None:
        self.judge_innuendo(**fields)
        outcomes = [r[0] for r in self.db.execute("SELECT outcome FROM judge_calls")]
        self.assertEqual(outcomes, ["invalid"])
        self.assertIsNone(self.db.execute("SELECT job_id FROM judgments").fetchone())
        self.assert_no_delivery()

    def test_innuendo_sends_confirmed_adult_dialogue_once(self) -> None:
        self.judge_innuendo(adult_man_and_woman=True, sexual_subtext=True)
        rows = self.db.execute("SELECT decision, interaction, adult_flirt FROM judgments")
        self.assertEqual([tuple(r) for r in rows], [("подходит", "dialogue", 1)])
        self.assertEqual(self.deliver(), "sent")
        self.assertEqual(self.deliver(), "idle")
        self.post.assert_called_once()
        rows = self.db.execute("SELECT reel_code, attempts, state FROM deliveries")
        self.assertEqual([tuple(r) for r in rows], [("Talk", 1, "sent")])

    def test_innuendo_records_rejection_without_confirmation(self) -> None:
        self.judge_innuendo(decision="мимо", adult_man_and_woman=False, sexual_subtext=False)
        rows = self.db.execute("SELECT decision, adult_flirt FROM judgments")
        self.assertEqual([tuple(r) for r in rows], [("мимо", 0)])
        self.assertIsNone(next_miss(self.db, "test", Config().model))
        self.assert_no_delivery()

    def rejected(self) -> None:
        self.reject_mismatches = True
        self.judge_innuendo(decision="мимо", adult_man_and_woman=False, sexual_subtext=False)

    def test_only_confirmed_current_miss_qualifies(self) -> None:
        self.rejected()
        interests = Interests(self.db, self.owner)
        self.assertTrue(interests.automatic("Talk", "codex"))
        self.assertFalse(interests.automatic("Example", "codex"))
        self.assertIsNone(next_miss(self.db, "other_run", Config().model))
        self.assertIsNone(next_miss(self.db, "test", "other_model"))
        self.db.execute("UPDATE judgments SET quotes='[{}]'")
        self.assertFalse(interests.claim_auto("Talk", "codex"))
        self.assert_no_delivery()

    def test_expired_decision_cannot_be_applied(self) -> None:
        self.rejected()
        self.db.execute("UPDATE judgments SET created_at=unixepoch()-901")
        self.assertFalse(Interests(self.db, self.owner).automatic("Talk", "codex"))

    def test_uncertainty_never_marks_a_miss(self) -> None:
        self.reject_mismatches = True
        self.judge_innuendo(
            decision="на проверку",
            interaction="unclear",
            missing=["Реплика"],
            adult_man_and_woman=False,
            sexual_subtext=False,
        )
        self.assertIsNone(next_miss(self.db, "test", Config().model))
        self.assertFalse(Interests(self.db, self.owner).automatic("Talk", "codex"))
        self.assert_no_delivery()

    def collect_once(self, enabled: bool = True) -> str:
        worker = Worker(
            "collector",
            Location(self.home, "test"),
            "test",
            adapt_feed=True,
            apply_interests=True,
            auto_dialogues=True,
            reject_mismatches=enabled,
        )
        with patch.object(Location, "binding", return_value=self.settings):
            return worker.step(self.db, Config(), lambda: True)

    @skipUnless(find_spec("playwright"), "нужен адаптер Instagram")
    def test_collector_opens_only_the_rejected_reel_once(self) -> None:
        self.rejected()

        def click(root: Path, chrome: bool, code: str, claim: Callable[[], bool]) -> str:
            self.assertEqual((root, code), (self.home, "Talk"))
            self.assertTrue(claim())
            return "applied"

        with patch("reels.adapters.instagram.interests.dismiss_miss", side_effect=click) as menu:
            self.assertEqual(self.collect_once(enabled=False), "idle")
            menu.assert_not_called()
            self.assertEqual(self.collect_once(), "miss_applied")
            self.assertEqual(self.collect_once(), "idle")
            menu.assert_called_once()
        row = self.db.execute("SELECT reason, status FROM auto_interest_attempts").fetchone()
        self.assertEqual(tuple(row), ("codex", "applied"))
        self.assert_no_delivery()
        self.client.evaluate.assert_called_once()

    @skipUnless(find_spec("playwright"), "нужен адаптер Instagram")
    def test_browser_stop_during_miss_pauses_collection(self) -> None:
        from reels.adapters.instagram.browser import BrowserStopped
        from reels.adapters.sqlite.runtime import take_source_notice

        self.rejected()
        reason = "Instagram ответил HTTP 429. Проверка остановлена."
        with patch(
            "reels.adapters.instagram.interests.dismiss_miss", side_effect=BrowserStopped(reason)
        ) as menu:
            self.assertEqual(self.collect_once(), "source_paused")
            self.assertEqual(self.store.paused(), reason)
            self.assertEqual(take_source_notice(self.db), reason)
            self.assertIsNone(take_source_notice(self.db))
            self.assertFalse(Interests(self.db, self.owner).automatic("Talk", "codex"))
            self.collect_once()
            menu.assert_called_once()
        self.assert_no_delivery()

    @skipUnless(find_spec("playwright"), "нужен адаптер Instagram")
    def test_pending_miss_waits_for_source_resume(self) -> None:
        self.rejected()
        self.store.pause("Требуется ручная проверка входа")
        with patch("reels.adapters.instagram.interests.dismiss_miss") as menu:
            self.assertEqual(self.collect_once(), "source_paused")
            menu.assert_not_called()
        self.assertIsNotNone(next_miss(self.db, "test", Config().model))

    @skipUnless(find_spec("playwright"), "нужен адаптер Instagram")
    def test_missing_button_does_not_reopen_the_reel(self) -> None:
        self.rejected()
        with patch("reels.adapters.instagram.interests.dismiss_miss", return_value="skipped") as m:
            self.assertEqual(self.collect_once(), "miss_skipped")
            self.assertEqual(self.collect_once(), "idle")
            m.assert_called_once()
        self.assertTrue(Interests(self.db, self.owner).automatic("Talk", "codex"))

    def test_owner_vote_while_opening_the_menu_blocks_claim(self) -> None:
        self.rejected()
        interests = Interests(self.db, self.owner)
        self.assertTrue(interests.automatic("Talk", "codex"))
        self.rate("Talk", "yes")
        self.assertFalse(interests.claim_auto("Talk", "codex"))

    def test_innuendo_blocks_approval_without_confirmed_adults(self) -> None:
        self.assert_invalid_approval(adult_man_and_woman=False, sexual_subtext=True)

    def test_innuendo_blocks_approval_without_subtext(self) -> None:
        self.assert_invalid_approval(adult_man_and_woman=True, sexual_subtext=False)

    def test_innuendo_requires_both_fields(self) -> None:
        self.assert_invalid_approval(sexual_subtext=True)

    def test_innuendo_requires_boolean_confirmation(self) -> None:
        self.assert_invalid_approval(adult_man_and_woman=True, sexual_subtext=1)

    def test_innuendo_rejects_legacy_flirt_bonus(self) -> None:
        self.assert_invalid_approval(adult_flirt=True)

    def test_innuendo_requires_dialogue_even_with_both_confirmations(self) -> None:
        self.assert_invalid_approval(
            interaction="exchange", adult_man_and_woman=True, sexual_subtext=True
        )

    def test_innuendo_blocks_retry_approved_under_previous_profile(self) -> None:
        self.prepare("Talk")
        # Даже положительный бонус прежнего профиля не заменяет две независимые проверки.
        self.client.evaluate.side_effect = None
        self.client.evaluate.return_value = answer(
            "Talk", interaction="dialogue", adult_flirt=True, quotes=[asdict(LINE)]
        )
        self.judge()
        self.post.side_effect = [TemporaryError(60), self.post.return_value]
        self.assertEqual(self.deliver(), "pending")
        self.assertEqual(self.deliver(), "rate_limited")
        configure(self.db, self.owner, focus="english-innuendo")
        changed = self.db.execute("UPDATE deliveries SET available_at_ms=0 WHERE state='pending'")
        self.assertEqual(changed.rowcount, 1)
        self.assertEqual(self.deliver(), "idle")
        self.post.assert_called_once()
        self.client.evaluate.assert_called_once()

    def test_older_candidates_and_already_checked_shows_do_not_consume_quota(self) -> None:
        self.reel("Old")
        self.prepare("Gesture")
        self.assertEqual(waiting_for_judge(self.db), 2)
        self.assertEqual(waiting_for_judge(self.db, feed_owner=self.owner), 1)
        self.judge()
        self.rate("Old", "yes")
        self.select()
        self.assertEqual(self.judge(), "idle")
        self.assertEqual(waiting_for_judge(self.db, feed_owner=self.owner), 0)
        self.client.evaluate.assert_called_once()

    def test_only_approved_dialogue_once_with_bound_buttons(self) -> None:
        self.reel("Old")
        self.reel("Foreign", configure(self.db, 8, focus="english-interaction"))
        box = Outbox(self.db, self.owner)
        manual = box.enqueue(self.reel("Manual", self.rule), "Ручной выбор")
        self.prepare("Gesture", "Talk")
        self.assertEqual(self.deliver(), "idle")
        self.judge()
        self.judge()
        codes = [call.args[0].reel_code for call in self.client.evaluate.call_args_list]
        self.assertCountEqual(codes, ["Gesture", "Talk"])
        self.assertEqual(self.deliver(), "sent")
        self.assertEqual(self.deliver(), "idle")
        self.assertEqual(box.get(manual.id), manual)
        self.post.assert_called_once()
        method, data, *_ = self.post.call_args.args
        self.assertEqual((method, data["chat_id"]), ("sendVideo", self.owner))
        keyboard = data["reply_markup"]["inline_keyboard"]
        self.assertIn("/Talk/", keyboard[0][0]["url"])
        choice = parse_choice(
            next(b["callback_data"] for b in keyboard[1] if b["callback_data"].endswith(":yes"))
        )
        result = process_choice(self.db, 23, 100, self.owner, 41, choice)
        assert result and result.card
        self.assertEqual((result.card.code, result.card.rating), ("Talk", "yes"))
        self.assertIsNone(result.next_after)

    def test_three_checks_even_when_no_dialogue_is_approved(self) -> None:
        self.prepare("No", "Unclear", "Gesture")
        for _ in range(3):
            self.judge()
        self.prepare("Later")
        self.assertEqual(self.judge(), "daily_limit")
        self.assertEqual(self.client.evaluate.call_count, 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM runtime_calls").fetchone()[0], 3)
        self.assertEqual(self.db.execute("SELECT count(*) FROM judgments").fetchone()[0], 3)
        self.assertEqual(self.deliver(), "idle")
        self.post.assert_not_called()

    def test_manual_codex_verdict_without_scheduled_call_is_not_sent(self) -> None:
        self.prepare("Talk")
        result = run_judge(self.queue, self.owner, self.store.folder, self.client)
        self.assertEqual(result["подходит"], 1)
        self.assertEqual(self.deliver(), "idle")
        self.post.assert_not_called()

    def test_pause_and_manual_review_before_delivery(self) -> None:
        self.prepare("Talk")
        local_command(self.db, "pause")
        self.assertEqual(self.judge(), "manual_pause")
        self.client.evaluate.assert_not_called()
        local_command(self.db, "resume")
        self.judge()
        local_command(self.db, "pause")
        self.assertEqual(self.deliver(), "manual_pause")
        local_command(self.db, "resume")
        self.feedback.add("Talk", "review")
        self.assertEqual(self.deliver(), "idle")
        self.post.assert_not_called()
        self.client.evaluate.assert_called_once()

    def test_changed_evidence_prevents_delivery(self) -> None:
        self.prepare("Talk")
        self.judge()
        self.assertEqual(self.db.execute("UPDATE judgments SET quotes='[]'").rowcount, 1)
        self.assertEqual(self.deliver(), "idle")
        self.post.assert_not_called()

    def test_retry_after_reuses_same_delivery_and_no_extra_check(self) -> None:
        self.prepare("Talk")
        self.judge()
        self.post.side_effect = [TemporaryError(60), self.post.return_value]
        self.deliver()
        self.assertEqual(self.deliver(), "rate_limited")
        self.post.assert_called_once()
        self.db.execute("UPDATE deliveries SET available_at_ms=0 WHERE state='pending'")
        self.assertEqual(self.deliver(), "sent")
        self.assertEqual(self.deliver(), "idle")
        rows = self.db.execute("SELECT reel_code, attempts, state FROM deliveries")
        self.assertEqual([tuple(r) for r in rows], [("Talk", 2, "sent")])
        self.assertEqual(self.post.call_count, 2)
        self.client.evaluate.assert_called_once()

    def test_lost_receipt_requires_owner_and_no_repeat(self) -> None:
        self.prepare("Talk")
        self.judge()
        self.post.side_effect = TemporaryError()
        self.assertEqual(self.deliver(), "unknown")
        self.assertEqual(self.deliver(), "review_required")
        self.post.assert_called_once()
        self.assertIsNone(self.feedback.current("Talk"))
