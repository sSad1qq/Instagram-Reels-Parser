"""Локальные оценки и резервирование кнопки без браузера и внешних запросов."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier

from reels.adapters.sqlite.control import local_command, process_reason
from reels.adapters.sqlite.database import open_database, read_database, transaction
from reels.adapters.sqlite.interests import Interest, Interests
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import configure

from .test_preferences import PreferenceFixture


class InterestTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        self.interests = Interests(self.db, self.owner)

    def test_only_confirmed_current_owner_votes_newest_first(self) -> None:
        for code in ("Yes", "No", "Views", "Seen", "Unsure", "Excluded", "Other", "Invalid"):
            self.add(code)
        self.rate("No", "no", "style")
        self.rate("Yes", "yes")
        self.rate("Views", "no", "views")
        self.rate("Seen", "no", "seen")
        self.rate("Unsure", "unsure")
        self.rate("Excluded", "yes")
        excluded = self.feedback.current("Excluded")
        assert excluded
        configure(self.db, self.owner, exclude=excluded["id"])
        self.rate("Other", "yes", owner=8)
        self.rate("Missing", "yes")
        self.rate("Invalid", "no")
        self.db.execute("UPDATE shows SET source_url='https://instagram.com/reel/Yes/' WHERE id=8")
        good = Interest("Yes", True, self.feedback.card("Yes").revision, 1)
        bad = Interest("No", False, self.feedback.card("No").revision, 2)
        with read_database(self.path) as db:
            interests = Interests(db, self.owner)
            self.assertEqual(interests.pending(0), [])
            self.assertEqual(interests.pending(1), [good])
            self.assertEqual(interests.pending(100), [good, bad])
            self.assertEqual(interests.choice("Yes"), good)
            self.assertEqual(interests.vote("No"), bad)
            for code in (
                "yes",
                "Views",
                "Seen",
                "Unsure",
                "Excluded",
                "Other",
                "Missing",
                "Invalid",
            ):
                with self.subTest(code=code):
                    self.assertIsNone(interests.vote(code))
                    self.assertIsNone(interests.choice(code))
            self.assertIsNone(
                db.execute("SELECT 1 FROM sqlite_master WHERE name='interest_attempts'").fetchone()
            )

    def test_attempt_survives_restart_and_later_explanation_without_duplicate(self) -> None:
        self.add("Rejected")
        event = self.feedback.reject_local(1)
        first = Interest("Rejected", False, event, 1)
        self.assertEqual(self.interests.choice(first.code), first)
        self.assertTrue(self.interests.claim(first))
        with open_database(self.path) as db:
            other = Interests(db, self.owner)
            self.assertFalse(other.claim(first))
            self.assertEqual(other.pending(5), [])
            self.assertEqual(other.vote(first.code), first)
            other.finish(first, "applied")
        self.rate(first.code, "no", "plot")
        self.assertIsNone(self.interests.choice(first.code))
        card = self.feedback.card(first.code)
        self.feedback.bind(card, 23, 100)
        self.feedback.bind_prompt(card, 23, 101)
        self.assertIsNotNone(process_reason(self.db, 23, 42, self.owner, 101, "Своя причина"))
        updated = self.interests.vote(first.code)
        assert updated
        self.assertGreater(updated.event_id, card.revision)
        self.assertFalse(self.interests.claim(updated))
        self.assertEqual(self.interests.pending(5), [])
        self.rate(first.code, "yes")
        corrected = self.interests.choice(first.code)
        assert corrected and corrected.positive
        self.assertTrue(self.interests.claim(corrected))
        self.interests.finish(corrected, "unknown")
        with open_database(self.path) as db:
            restarted = Interests(db, self.owner)
            self.assertFalse(restarted.claim(corrected))
            self.assertIsNone(restarted.choice(first.code))
            self.assertEqual(restarted.vote(first.code), corrected)
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            rows = db.execute("SELECT status FROM interest_attempts ORDER BY event_id")
            self.assertEqual([row[0] for row in rows], ["applied", "unknown"])
            self.assertIsNone(db.execute("SELECT 1 FROM deliveries").fetchone())

    def test_claim_rechecks_identity_vote_and_exclusions_after_lookup(self) -> None:
        self.add("Original")
        self.rate("Original", "yes")
        item = self.interests.choice("Original")
        assert item
        self.assertFalse(Interests(self.db, 8).claim(item))
        self.assertFalse(self.interests.claim(replace(item, show_id=99)))
        self.assertFalse(self.interests.claim(replace(item, positive=False)))
        self.assertFalse(self.interests.claim(replace(item, code="Other")))
        row = self.feedback.current(item.code)
        assert row
        configure(self.db, self.owner, exclude=row["id"])
        self.assertFalse(self.interests.claim(item))
        configure(self.db, self.owner, include=row["id"])
        self.rate(item.code, "no")
        self.assertFalse(self.interests.claim(item))
        revised = self.interests.choice(item.code)
        assert revised
        self.rate(item.code, "no", "seen")
        self.assertFalse(self.interests.claim(revised))
        self.assertEqual(self.interests.pending(10), [])

    def test_only_one_connection_can_claim_the_first_attempt(self) -> None:
        self.add("Original")
        self.rate("Original", "yes")
        ready = Barrier(2, timeout=5)

        def reserve() -> bool:
            with open_database(self.path) as db:
                interests = Interests(db, self.owner)
                item = interests.choice("Original")
                assert item
                ready.wait()
                return interests.claim(item)

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [pool.submit(reserve) for _ in range(2)]
            self.assertCountEqual([claim.result() for claim in claims], [True, False])
        self.assertEqual(self.interests.pending(5), [])

    def test_manual_source_and_recovery_pause_block_claim_without_consuming_vote(self) -> None:
        self.add("Original")
        self.rate("Original", "yes")
        configure(self.db, self.owner, focus="english-innuendo")
        item = self.interests.choice("Original")
        assert item

        def blocked() -> None:
            self.assertFalse(self.interests.claim(item))
            self.assertFalse(self.interests.automatic("Other", "ai"))
            self.assertFalse(self.interests.claim_auto("Other", "ai"))

        local_command(self.db, "pause")
        blocked()
        local_command(self.db, "resume")
        self.store.pause("Источник на паузе")
        blocked()
        self.db.execute("DELETE FROM collector_pause")
        self.db.execute(
            "INSERT INTO recovery_hold(id, created_at, source_schema) VALUES (1, 'test', 15)"
        )
        blocked()
        self.db.execute("DELETE FROM recovery_hold")
        with transaction(self.db):
            self.assertFalse(self.interests.claim(item))
            self.assertFalse(self.interests.claim_auto("Other", "ai"))
        self.assertTrue(self.interests.claim_auto("Other", "ai"))
        self.assertTrue(self.interests.claim(item))
        self.assertFalse(self.interests.claim(item))
        self.assertEqual(self.interests.pending(5), [])

    def test_finish_can_only_record_the_reserved_owner_and_vote_once(self) -> None:
        self.add("Original")
        self.rate("Original", "yes")
        item = self.interests.choice("Original")
        assert item
        with self.assertRaises(ValueError):
            self.interests.finish(item, "applied")
        self.assertTrue(self.interests.claim(item))
        with self.assertRaises(ValueError):
            self.interests.finish(item, "retry")
        with self.assertRaises(ValueError):
            Interests(self.db, 8).finish(item, "applied")
        with self.assertRaises(ValueError):
            self.interests.finish(replace(item, positive=False), "applied")
        self.rate(item.code, "no")
        local_command(self.db, "pause")
        self.interests.finish(item, "unknown")
        with self.assertRaises(ValueError):
            self.interests.finish(item, "applied")
        self.assertEqual(
            self.db.execute("SELECT status FROM interest_attempts").fetchone()[0], "unknown"
        )

    def test_auto_requires_valid_code_allowed_reason_and_latest_owner_profile(self) -> None:
        self.assertFalse(self.interests.automatic("Fresh", "ai"))
        configure(self.db, 8, focus="english-innuendo")
        self.assertFalse(self.interests.claim_auto("Fresh", "language"))
        configure(self.db, self.owner, focus="english-innuendo")
        configure(self.db, 8, focus="english-interaction")
        for code in ("", "audio", "T" * 129, "Fresh/", "Copied?track=2"):
            self.assertFalse(self.interests.claim_auto(code, "language"))
        for reason in ("scene", "unknown", "AI", "", "language "):
            self.assertFalse(self.interests.automatic("Fresh", reason))
            self.assertFalse(self.interests.claim_auto("Fresh", reason))
        with read_database(self.path) as db:
            interests = Interests(db, self.owner)
            self.assertTrue(interests.automatic("Fresh", "ai"))
            self.assertTrue(interests.automatic("Fresh", "language"))
            self.assertIsNone(
                db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='auto_interest_attempts'"
                ).fetchone()
            )
        configure(self.db, self.owner, focus="english-interaction")
        self.assertFalse(self.interests.claim_auto("Fresh", "ai"))

    def test_auto_rechecks_even_unrated_items_and_pending_deliveries_before_click(self) -> None:
        self.add("Delivery")
        configure(self.db, self.owner, focus="english-innuendo")
        self.rate("Vote", "yes", owner=8)
        Outbox(self.db, 8).enqueue(1, "Другой получатель")
        for code in ("Delivery", "Vote", "Unrated"):
            self.assertTrue(self.interests.automatic(code, "ai"))
        Outbox(self.db, self.owner).enqueue(1, "Ожидает отправки")
        self.rate("Vote", "unsure")
        self.feedback.add("Unrated", "review")
        for code in ("Delivery", "Vote", "Unrated"):
            self.assertFalse(self.interests.claim_auto(code, "ai"))
            self.assertFalse(self.interests.automatic(code, "language"))

    def test_auto_is_case_sensitive_durable_and_creates_no_owner_events(self) -> None:
        rule = configure(self.db, self.owner, focus="english-innuendo")
        self.assertTrue(self.interests.claim_auto("Fresh", "language"))
        self.assertTrue(self.interests.claim_auto("fresh", "ai"))
        self.assertTrue(self.interests.claim_auto("Crash", "ai"))
        with self.assertRaises(ValueError):
            self.interests.finish_auto("Fresh", "retry")
        with self.assertRaises(ValueError):
            Interests(self.db, 8).finish_auto("Fresh", "applied")
        self.interests.finish_auto("Fresh", "applied")
        self.interests.finish_auto("fresh", "unknown")
        with self.assertRaises(ValueError):
            self.interests.finish_auto("fresh", "applied")
        with open_database(self.path) as db:
            restarted = Interests(db, self.owner)
            for code in ("Fresh", "fresh", "Crash"):
                self.assertFalse(restarted.automatic(code, "ai"))
                self.assertFalse(restarted.claim_auto(code, "language"))
                self.assertIsNone(restarted.vote(code))
            self.assertEqual(restarted.pending(20), [])
            rows = db.execute(
                "SELECT rule_id, reason, status FROM auto_interest_attempts ORDER BY rowid"
            )
            self.assertEqual(
                [tuple(r) for r in rows],
                [(rule, "language", "applied"), (rule, "ai", "unknown"), (rule, "ai", "claimed")],
            )
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            for table in (
                "bot_updates",
                "feedback_items",
                "feedback_events",
                "deliveries",
                "shows",
            ):
                self.assertIsNone(db.execute(f"SELECT 1 FROM {table}").fetchone())

    def test_auto_no_blocks_only_duplicate_no_and_keeps_manual_changes(self) -> None:
        configure(self.db, self.owner, focus="english-innuendo")
        self.assertTrue(self.interests.claim_auto("Original", "language"))
        self.interests.finish_auto("Original", "unknown")
        self.add("Original")
        self.rate("Original", "no", "style")
        vote = self.interests.vote("Original")
        assert vote and not vote.positive
        self.assertIsNone(self.interests.choice("Original"))
        self.assertFalse(self.interests.claim(vote))
        self.assertEqual(self.interests.pending(1), [])
        self.rate("Original", "yes")
        corrected = self.interests.choice("Original")
        assert corrected and corrected.positive
        self.assertEqual(self.interests.pending(1), [corrected])
        self.assertTrue(self.interests.claim(corrected))
        self.interests.finish(corrected, "applied")
        self.rate("Original", "no")
        changed = self.interests.choice("Original")
        assert changed and not changed.positive
        self.assertTrue(self.interests.claim(changed))

    def test_two_connections_cannot_reserve_same_auto_button_for_different_reasons(self) -> None:
        configure(self.db, self.owner, focus="english-innuendo")
        ready = Barrier(2, timeout=5)

        def reserve(reason: str) -> bool:
            with open_database(self.path) as db:
                interests = Interests(db, self.owner)
                self.assertTrue(interests.automatic("Original", reason))
                ready.wait()
                return interests.claim_auto("Original", reason)

        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = [pool.submit(reserve, reason) for reason in ("ai", "language")]
            self.assertCountEqual([claim.result() for claim in claims], [True, False])
