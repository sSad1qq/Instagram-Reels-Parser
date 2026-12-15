import unittest
from dataclasses import replace

from reels.adapters.synthetic import synthetic_observation
from reels.domain.observation import Metric


class ObservationTests(unittest.TestCase):
    def test_showing_key_depends_only_on_session_and_position(self) -> None:
        first = synthetic_observation()
        repeated = replace(first, position=2)
        other_session = replace(first, session_id="second")
        updated = replace(first, authors=("another_author",), likes=Metric(raw="3", value=3))

        self.assertEqual(first.key, ("demo", 1))
        self.assertEqual(repeated.reel_code, first.reel_code)
        self.assertNotEqual(first.key, repeated.key)
        self.assertNotEqual(first.key, other_session.key)
        self.assertEqual(first.key, updated.key)

    def test_session_and_position_are_required(self) -> None:
        sample = synthetic_observation()
        with self.assertRaises(ValueError):
            replace(sample, session_id="  ")
        for position in (0, -1, True):
            with self.subTest(position=position), self.assertRaises(ValueError):
                replace(sample, position=position)

    def test_naive_timestamp_is_rejected(self) -> None:
        sample = synthetic_observation()
        with self.assertRaises(ValueError):
            replace(sample, observed_at=sample.observed_at.replace(tzinfo=None))

    def test_incomplete_publication_is_rejected(self) -> None:
        sample = synthetic_observation()
        for code in ("", " ", "two codes"):
            with self.subTest(code=code), self.assertRaises(ValueError):
                replace(sample, reel_code=code)
        with self.assertRaises(ValueError):
            replace(sample, source_url=" ")
        with self.assertRaises(ValueError):
            replace(sample, authors=("demo_author", ""))

    def test_hidden_and_zero_counts_are_distinct(self) -> None:
        sample = synthetic_observation()
        self.assertIsNone(sample.likes)
        self.assertEqual(sample.comments, Metric(raw="0", value=0))

    def test_invalid_metric_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            Metric(raw=" ", value=0)
        for value in (-1, False):
            with self.subTest(value=value), self.assertRaises(ValueError):
                Metric(raw="0", value=value)
