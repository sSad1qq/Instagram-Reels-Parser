import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from reels.adapters.sqlite.database import open_database, transaction
from reels.adapters.sqlite.storage import history, load_sample, save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import Media, Sample
from reels.domain.observation import Metric
from reels.domain.statistics import Details


class StorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "reels.sqlite3"
        self.feed = synthetic_observation()
        self.session = self.feed.session_id
        self.first = Sample(1, self.feed, None, caption="Тест 'один' 🎬")

    def test_one_publication_different_authors_links_and_measurements(self) -> None:
        later = replace(
            self.feed,
            position=2,
            authors=("third", self.feed.authors[0]),
            source_url="https://example.invalid/third/reel/Demo_01x/",
            observed_at=self.feed.observed_at + timedelta(hours=1),
            likes=Metric(raw="8", value=8),
            views=Metric(raw="13 200", value=13_200),
        )
        second = Sample(2, later, None)
        with open_database(self.path) as db:
            self.assertEqual(save_sample(db, self.session, self.first), "new_reel")
            self.assertEqual(save_sample(db, self.session, second), "new_show")
        with open_database(self.path) as db:
            self.assertEqual(save_sample(db, self.session, second), "unchanged")
            self.assertEqual(history(db, self.feed.reel_code), [self.first, second])
            self.assertEqual(
                [r[0] for r in db.execute("SELECT source_url FROM publications")],
                [self.feed.source_url],
            )
            self.assertCountEqual(
                [r[0] for r in db.execute("SELECT username FROM publication_authors")],
                [*self.feed.authors, "third"],
            )
            self.assertEqual(
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT raw, value, rounded FROM measurements "
                        "WHERE field = 'views' ORDER BY measured_at"
                    )
                ],
                [("12,5 тыс.", 12_500, 1), ("13 200", 13_200, 0)],
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_separate_sessions_and_case_sensitive_codes_in_time_order(self) -> None:
        before = replace(
            self.feed,
            session_id="earlier",
            observed_at=(self.feed.observed_at - timedelta(seconds=1)).astimezone(
                timezone(timedelta(hours=3))
            ),
        )
        other = replace(
            self.feed,
            position=2,
            reel_code="demo_01x",
            source_url="https://example.invalid/reel/demo_01x/",
            authors=(),
        )
        earlier, separate = Sample(1, before, None), Sample(2, other, None)
        with open_database(self.path) as db:
            save_sample(db, self.session, self.first)
            self.assertEqual(save_sample(db, before.session_id, earlier), "new_show")
            self.assertEqual(save_sample(db, self.session, separate), "new_reel")
            self.assertEqual(history(db, self.feed.reel_code), [earlier, self.first])
            self.assertEqual(history(db, other.reel_code), [separate])
            self.assertEqual(history(db, "missing"), [])

    def test_profile_measurement_can_arrive_later_and_be_replayed(self) -> None:
        feed = replace(
            self.feed,
            views=None,
            reposts=Metric(raw="0", value=0),
            shares=Metric(raw="4", value=4),
        )
        first = Sample(1, feed, None, Media(True, False, "decoded"), published_at="вчера")
        details = Details(
            profile_views=Metric(raw="1K", value=1000, rounded=True),
            views_checked_at=feed.observed_at + timedelta(minutes=30),
            post_time="2026-01-01T13:30:00+03:00",
            post_checked_at=feed.observed_at + timedelta(seconds=3),
            author_index=1,
            pages=3,
            scrolls=2,
            elapsed_ms=5600,
        )
        second = replace(first, details=details)
        with open_database(self.path) as db:
            save_sample(db, self.session, first)
            self.assertEqual(save_sample(db, self.session, second), "supplemented")
        with open_database(self.path) as db:
            for event in (second, first):
                self.assertEqual(save_sample(db, self.session, event), "unchanged")
            result = load_sample(db, self.session, 1)
            self.assertEqual(result, second)
            assert result and result.observation
            self.assertIsNone(result.observation.views)
            self.assertIsNone(result.observation.likes)
            self.assertEqual(result.observation.comments, Metric(raw="0", value=0))
            self.assertEqual(result.statistics.views_per_hour, 500)
            self.assertEqual(result.statistics.views_source, "profile")
            self.assertEqual(result.statistics.date_source, "post")
            self.assertEqual(
                [
                    tuple(r)
                    for r in db.execute(
                        "SELECT field, measured_at FROM measurements WHERE source = 'profile'"
                    )
                ],
                [("views", "2026-01-01T12:30:00+00:00")],
            )

    def test_missing_fields_and_skipped_positions_stay_distinct(self) -> None:
        first = replace(
            self.first,
            observation=replace(self.feed, views=None, comments=None),
            details=Details(views_reason="нет подходящего автора", post_reason="нет даты"),
        )
        skipped = Sample(2, None, "нет воспроизведения", Media(False, None, "unknown"))
        with open_database(self.path) as db:
            save_sample(db, self.session, first)
            self.assertEqual(save_sample(db, self.session, skipped), "skipped")
            self.assertEqual(save_sample(db, self.session, skipped), "unchanged")
            self.assertEqual(history(db, self.feed.reel_code), [first])
            self.assertEqual(load_sample(db, self.session, 2), skipped)
            self.assertIsNone(load_sample(db, self.session, 3))
            self.assertIsNone(
                db.execute("SELECT reel_code FROM shows WHERE position=2").fetchone()[0]
            )
            self.assertEqual(db.execute("SELECT COUNT(*) FROM measurements").fetchone()[0], 0)

    def test_conflict_never_overwrites_or_creates_another_publication(self) -> None:
        original = replace(self.first, details=Details(post_reason="статья недоступна"))
        with open_database(self.path) as db:
            save_sample(db, self.session, original)
            for event in (
                replace(self.first, observation=replace(self.feed, reel_code="other")),
                replace(self.first, observation=replace(self.feed, comments=None)),
                replace(self.first, details=Details(post_reason="нет даты")),
                Sample(1, None, "смена карточки"),
            ):
                with self.subTest(event=event), self.assertRaises(ValueError):
                    save_sample(db, self.session, event)
            self.assertEqual(load_sample(db, self.session, 1), original)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM publications").fetchone()[0], 1)

    def test_mid_write_failure_is_atomic_and_retryable(self) -> None:
        with open_database(self.path) as db:
            db.execute(
                """CREATE TEMP TRIGGER fail_write BEFORE INSERT ON measurements
                   WHEN NEW.field = 'comments' BEGIN SELECT RAISE(ABORT, 'stop'); END"""
            )
            with self.assertRaises(sqlite3.IntegrityError):
                save_sample(db, self.session, self.first)
            self.assertFalse(db.in_transaction)
        with open_database(self.path) as db:
            for table in ("publications", "shows", "show_authors", "measurements"):
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            self.assertEqual(save_sample(db, self.session, self.first), "new_reel")

    def test_outer_transaction_controls_commit(self) -> None:
        with open_database(self.path) as db:
            with self.assertRaises(RuntimeError), transaction(db):
                save_sample(db, self.session, self.first)
                self.assertEqual(load_sample(db, self.session, 1), self.first)
                raise RuntimeError("сбой следующего шага")
            self.assertIsNone(load_sample(db, self.session, 1))

    def test_concurrent_replay_uses_one_show(self) -> None:
        start = Barrier(2, timeout=5)

        def replay() -> str:
            with open_database(self.path) as db:
                start.wait()
                return save_sample(db, self.session, self.first)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(replay) for _ in range(2)]
            self.assertCountEqual([event.result() for event in results], ["new_reel", "unchanged"])
        with open_database(self.path) as db:
            self.assertEqual(history(db, self.feed.reel_code), [self.first])
