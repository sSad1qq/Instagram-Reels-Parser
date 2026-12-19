"""Журнал на диске, реальные транзакции и имитация ответов Telegram."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from reels.adapters.instagram.fields import reel_url
from reels.adapters.sqlite.control import (
    collection_enabled,
    next_offset,
    process_review,
    process_update,
)
from reels.adapters.sqlite.database import open_database, transaction
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.storage import load_sample, save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.adapters.telegram.api import TelegramError, TemporaryError
from reels.application.outbox import Delivery, Review, review_text
from reels.application.probe import Sample
from reels.domain.observation import Metric
from reels.domain.statistics import Details
from reels.runtime.cards import video_caption
from reels.runtime.sender import send_one


def show(db: sqlite3.Connection, number: int = 1, code: str = "Demo_01x") -> None:
    obs = replace(
        synthetic_observation(),
        position=number,
        reel_code=code,
        source_url=f"https://instagram.com/author/reels/{code}/?secret=hidden",
    )
    save_sample(db, obs.session_id, Sample(number, obs, None))


class OutboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "reels.sqlite3"
        self.db = self.enterContext(open_database(self.path))
        self.now = 5000
        self.box = Outbox(self.db, 10, clock_ms=lambda: self.now)
        show(self.db)

    def test_v4_upgrade_preserves_offsets_pause_and_show_and_rolls_back_on_error(self) -> None:
        path = self.path.with_name("v4.db")
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            old.row_factory = sqlite3.Row
            folder = files("reels.adapters.sqlite")
            for name in (
                "001_storage.sql",
                "002_jobs.sql",
                "003_collector.sql",
                "004_bot_control.sql",
            ):
                old.executescript(folder.joinpath(name).read_text())
            old.execute("PRAGMA application_id = 0x5245454C")
            old.execute("PRAGMA user_version = 4")
            show(old)
            old.execute("UPDATE control_settings SET collection_enabled=0")
            for bot, number in ((77, 100), (88, 8), (77, 3)):
                old.execute(
                    "INSERT INTO bot_updates(bot_id,update_id,command) VALUES (?,?,'status')",
                    (bot, number),
                )
            before = load_sample(old, "demo", 1)
        original = path.read_bytes()
        migration = folder.joinpath("005_outbox.sql").read_text()
        broken = path.parent / "005_outbox.sql"
        broken.write_text(migration + "\nINVALID SQL;")
        with (
            patch("reels.adapters.sqlite.database.files", return_value=path.parent),
            self.assertRaises(sqlite3.OperationalError),
            open_database(path),
        ):
            self.fail("Открыта частично обновлённая база")
        self.assertEqual(original, path.read_bytes())
        for _ in range(2):
            with open_database(path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertFalse(collection_enabled(db))
                self.assertEqual(next_offset(db, 77), 4)
                self.assertEqual(next_offset(db, 88), 9)
                self.assertEqual(load_sample(db, "demo", 1), before)
                self.assertEqual(db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0], 0)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")

    def test_one_snapshot_per_recipient_and_case_sensitive_reel_across_restarts(self) -> None:
        first = self.box.enqueue(1, "Одобрено", trial="offline")
        show(self.db, 2)
        show(self.db, 3, "demo_01x")
        self.db.execute("UPDATE show_authors SET username = 'other' WHERE show_id = 2")
        self.assertEqual(self.box.enqueue(2, "Новый критерий"), first)
        self.assertNotEqual(self.box.enqueue(3, "Другой код").id, first.id)
        self.assertNotIn("hidden", first.text)
        self.assertNotIn("Одобрено", repr(first))
        other = Outbox(self.db, 11)
        self.assertNotEqual(other.enqueue(2, "Другой получатель").id, first.id)
        self.assertIsNone(other.claim(first.id))
        with self.assertRaises(ValueError):
            other.get(first.id)

        def deliver(card: Delivery) -> int:
            self.assertFalse(self.db.in_transaction)
            with open_database(self.path) as observer:
                self.assertEqual(Outbox(observer, 10).get(first.id), card)
                self.assertEqual(card.state, "sending")
                self.assertIsNone(Outbox(observer, 10).claim(first.id))
                status = process_update(observer, 1, 1, "status", owner=10)
                assert status
                self.assertEqual(status.deliveries, {"pending": 1, "sending": 1})
            return 835

        sent = send_one(self.box, deliver, first.id)
        assert sent
        self.assertEqual((sent.state, sent.message_id, sent.attempts), ("sent", 835, 1))
        with open_database(self.path) as db:
            box = Outbox(db, 10)
            self.assertEqual(box.enqueue(2, "Повтор"), sent)
            self.assertIsNone(box.claim(first.id))
            self.assertFalse(sent.confirmed_by_owner)
            self.assertEqual(box.to_review(), [])

    def test_metrics_and_caption_come_from_only_the_approved_show(self) -> None:
        obs = replace(
            synthetic_observation(),
            source_url="/reel/Demo_01x/",
            position=2,
            views=None,
            reposts=Metric(raw="10", value=10),
        )
        details = Details(
            post_time="2026-01-01T10:00:00+03:00",
            post_checked_at=obs.observed_at,
            profile_views=Metric(raw="1,2 тыс.", value=1200, rounded=True),
            views_checked_at=obs.observed_at + timedelta(seconds=2),
        )
        sample = Sample(2, obs, None, caption="Тема\n\u202e" + "🍀" * 5000, details=details)
        save_sample(self.db, obs.session_id, sample)
        card = self.box.enqueue(2, "Ручной выбор", trial="sandbox")
        self.assertIn("Тест · sandbox", card.text)
        self.assertIn("Тема", card.text)
        self.assertNotIn("\u202e", card.text)
        self.assertLess(len(card.text.encode("utf-16-le")) // 2, 4096)
        for part in (
            "≈ 1 200",
            "Комментарии — 0",
            "Репосты — 10",
            "01.01.2026 07:00 UTC",
            "Ручной выбор",
        ):
            self.assertIn(part, card.text)
        self.assertNotIn("12 500", card.text)
        self.assertNotIn("Лайки", card.text)
        self.assertIn("Просмотры ≈ 1 200", video_caption(card.text))
        self.assertEqual(reel_url(card.reel_code), "https://www.instagram.com/reel/Demo_01x/")

    def test_unknown_views_do_not_block_a_card_or_use_likes(self) -> None:
        obs = replace(
            synthetic_observation(),
            source_url="/reel/Demo_01x/",
            position=2,
            views=None,
            likes=Metric(raw="85", value=85),
        )
        save_sample(self.db, obs.session_id, Sample(2, obs, None))
        card = self.box.enqueue(2, "Выбран вручную")
        self.assertIn("Просмотры — нет данных", card.text)
        self.assertIn("Лайки — 85", card.text)
        self.assertEqual(card.state, "pending")

    def test_publication_day_survives_video_truncation_and_repeated_show(self) -> None:
        show(self.db, 2)
        self.db.execute("UPDATE shows SET published_at='2025-12-29' WHERE id=1")
        self.db.execute("UPDATE shows SET caption=? WHERE id=2", ("🌽" * 350,))
        card = self.box.enqueue(2, "🎥" * 500, trial="test")
        caption = video_caption(card.text)
        self.assertIn("Опубликовано 29.12.2025\n", caption)
        self.assertEqual(caption.count("Опубликовано"), 1)
        self.assertLessEqual(len(caption.encode("utf-16-le")) // 2, 1024)
        self.db.execute("UPDATE shows SET published_at='2025-12-30' WHERE id=2")
        self.assertEqual(self.box.enqueue(2, "Повтор"), card)

    def test_no_card_for_skips_bad_links_or_missing_reason(self) -> None:
        save_sample(self.db, "demo", Sample(2, None, "нет показа"))
        for index in (2, 55):
            with self.assertRaises(ValueError):
                self.box.enqueue(index, "Тест")
        for reason in ("", " ", "а" * 501, "\u202e"):
            with self.assertRaises(ValueError):
                self.box.enqueue(1, reason)
        for link in ("/reels/audio/33/", "/reel/Other/", "https://other.invalid/reel/Demo_01x/"):
            self.db.execute("UPDATE shows SET source_url=? WHERE id=1", (link,))
            with self.assertRaises(ValueError):
                self.box.enqueue(1, "Тест")
        self.assertIsNone(self.box.claim())

    def test_digest_rollback_and_no_sending_inside_outer_transaction(self) -> None:
        with self.assertRaises(RuntimeError), transaction(self.db):
            self.box.enqueue(1, "Одобрено")
            self.box.claim()
        self.assertIsNone(self.box.claim())
        self.box.enqueue(1, "Повтор")
        with self.assertRaises(sqlite3.IntegrityError), transaction(self.db):
            self.db.execute("UPDATE deliveries SET state='sent',available_at_ms=NULL,attempts=1")

    def test_unknown_waits_for_owner_and_old_review_key_cannot_retry_again(self) -> None:
        item = self.box.enqueue(1, "Тест")
        send = Mock(side_effect=TemporaryError())
        send_one(self.box, send)
        self.now += 30 * 86400 * 1000
        with open_database(self.path) as db:
            box = Outbox(db, 10)
            self.assertEqual(box.recover(), 0)
            self.assertEqual(box.enqueue(1, "Повтор").state, "unknown")
            self.assertIsNone(send_one(box, send))
            send.assert_called_once()
            first = box.to_review()[0]
            self.assertFalse(Outbox(db, 11).resolve(first.key, "retry"))
            self.assertTrue(box.resolve(first.key, "retry"))
            self.assertFalse(box.resolve(first.key, "retry"))
            send_one(box, send)
            self.assertEqual(send.call_count, 2)
            self.assertFalse(box.resolve(first.key, "retry"))
            second = box.to_review()[0]
            self.assertNotEqual(second.key, first.key)
            self.assertTrue(box.resolve(second.key, "sent"))
            self.assertFalse(box.resolve(second.key, "retry"))
            self.assertIsNone(send_one(box, send))
            final = box.get(item.id)
            self.assertEqual((final.state, final.attempts, final.message_id), ("sent", 2, None))
            self.assertTrue(final.confirmed_by_owner)
            rows = db.execute("SELECT outcome,decision FROM delivery_attempts ORDER BY number")
            self.assertEqual([tuple(r) for r in rows], [("unknown", "retry"), ("unknown", "sent")])

    def test_explicit_rejection_and_rate_limit_are_distinct(self) -> None:
        item = self.box.enqueue(1, "Тест")
        show(self.db, 2, "Other")
        other = self.box.enqueue(2, "Ещё один")
        send = Mock(side_effect=[TemporaryError(17), TelegramError("Отказ"), 999])
        send_one(self.box, send, item.id)
        self.assertEqual(self.box.get(item.id).available_at_ms, self.now + 17000)
        self.now += 16999
        self.assertIsNone(send_one(self.box, send, item.id))
        self.assertIsNone(send_one(self.box, send, other.id))
        self.now += 1
        send_one(self.box, send, item.id)
        self.assertEqual(self.box.get(item.id).state, "failed")
        self.assertIsNone(send_one(self.box, send, item.id))
        key = self.box.to_review()[0].key
        self.assertFalse(self.box.resolve(key, "sent"))
        self.assertTrue(self.box.resolve(key, "retry"))
        send_one(self.box, send, item.id)
        self.assertEqual(self.box.get(item.id).message_id, 999)
        self.assertEqual(send.call_count, 3)

    def test_interruption_and_stale_acknowledgement(self) -> None:
        self.box.enqueue(1, "Тест")
        old = self.box.claim()
        assert old
        self.assertEqual(self.box.recover(), 1)
        attempt = self.box.to_review()[0]
        self.assertEqual(attempt.outcome, "interrupted")
        self.assertTrue(self.box.resolve(attempt.key, "retry"))
        current = self.box.claim()
        assert current
        with self.assertRaises(ValueError):
            self.box.finish(old, "sent", message_id=1)
        self.assertEqual(self.box.get(old.id), current)
        self.box.finish(current, "sent", message_id=2)
        self.assertEqual(self.box.get(old.id).message_id, 2)

    def test_successful_api_call_followed_by_sql_failure_cannot_resend(self) -> None:
        card = self.box.enqueue(1, "Тест")
        self.db.execute("""CREATE TEMP TRIGGER fail_commit AFTER UPDATE ON delivery_attempts
                        BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        send = Mock(return_value=1)
        with self.assertRaises(sqlite3.IntegrityError):
            send_one(self.box, send)
        self.assertEqual(self.box.get(card.id).state, "sending")
        with open_database(self.path) as db:
            new = Outbox(db, 10)
            self.assertEqual(new.recover(), 1)
            self.assertIsNone(send_one(new, send))
            self.assertEqual(new.get(card.id).state, "unknown")
        send.assert_called_once()

    def test_review_and_update_offset_are_atomic_and_replay_safe(self) -> None:
        card = self.box.enqueue(1, "Тест")
        send_one(self.box, Mock(side_effect=TemporaryError()))
        request = Review("retry", self.box.to_review()[0].key)
        self.db.execute("""CREATE TEMP TRIGGER stop_review AFTER UPDATE ON deliveries
                        BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            process_review(self.db, 1, 55, 10, request)
        self.assertEqual(next_offset(self.db, 1), 0)
        self.assertEqual(self.box.get(card.id).state, "unknown")
        self.db.execute("DROP TRIGGER stop_review")
        self.assertIsNotNone(process_review(self.db, 1, 55, 10, request))
        self.assertEqual(next_offset(self.db, 1), 56)
        self.assertEqual(self.box.get(card.id).state, "pending")
        self.assertIsNone(process_review(self.db, 1, 55, 10, request))

    def test_review_pagination_does_not_hide_unresolved_attempts(self) -> None:
        for i in range(1, 8):
            if i > 1:
                show(self.db, i, f"Sample{i}")
            self.box.enqueue(i, "Тест")
            send_one(self.box, Mock(side_effect=TemporaryError()))
        first = review_text(self.box.to_review(), "/review")
        self.assertIn("Дальше — /review 5", first)
        self.assertNotIn("Sample6", first)
        second = review_text(self.box.to_review(5), "/review")
        self.assertIn("Sample6", second)
        self.assertIn("Sample7", second)
        self.assertNotIn("Дальше", second)
