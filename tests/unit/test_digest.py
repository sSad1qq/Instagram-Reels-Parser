"""Проверки ранжирования и группировки, независимые от SQLite и внешних систем."""

import unittest
from dataclasses import replace
from math import sqrt

from reels.domain.digest import DEFAULT_LIMIT, Counter, Entry, Frames, is_copy, select


def frames(*numbers: int) -> Frames:
    return tuple(tuple(float(i == n) for i in range(20)) for n in numbers)


def item(show: int, score: float, **metrics: Counter) -> Entry:
    return Entry(show, "A", score, frames(*([show] * 6)), metrics)


class RankingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.first = item(1, 0.9, views=Counter(1000, 3600))
        self.second = item(2, 0.85, views=Counter(800, 1800))

    def test_optional_bonus_only_changes_close_calls(self) -> None:
        ordinary = item(1, 0.80, views=Counter(1000, 600))
        bonus = replace(item(2, 0.79, views=Counter(50, 900)), adult_flirt=True)
        self.assertEqual(select([ordinary, bonus], {}, 2).shows, [2, 1])
        self.assertEqual(select([replace(ordinary, score=0.83), bonus], {}, 2).shows, [1, 2])
        self.assertEqual(select([ordinary], {}, 2).shows, [1])

    def test_compare_rates_only_within_similar_content_and_age(self) -> None:
        self.assertEqual(select([self.first, self.second], {}, 1).shows, [2])
        for other in (
            replace(self.second, example="B"),
            replace(self.second, score=0.849999),
            item(2, 0.9, views=Counter(100_000, 7201)),
            item(2, 0.9, views=Counter(100_000, 0)),
            item(2, 0.9, likes=Counter(10_000, 3600)),
            item(2, 0.9),
            item(2, 0.9, views=Counter(1000, 3600)),
        ):
            with self.subTest(other=other.show):
                self.assertEqual(select([other, self.first], {}, 2).shows, [1, 2])

    def test_first_shared_counter_zero_and_unknown_are_distinct(self) -> None:
        likes = item(1, 0.9, likes=Counter(0, 1000))
        other = item(2, 0.87, views=Counter(0, 1200), likes=Counter(10, 1200))
        self.assertEqual(select([likes, other], {}, 2).shows, [2, 1])
        both = item(1, 0.9, views=Counter(1, 1000), likes=Counter(0, 1000))
        self.assertEqual(select([both, other], {}, 2).shows, [1, 2])
        self.assertEqual(select([self.first, item(3, 0.88), self.second], {}, 3).shows, [1, 3, 2])

    def test_one_best_copy_and_no_filling_empty_slots(self) -> None:
        original = replace(self.first, frames=self.second.frames)
        other = item(3, 0.8)
        chosen = select([other, original, self.second], {}, DEFAULT_LIMIT)
        self.assertEqual(chosen.shows, [2, 3])
        self.assertEqual(chosen.copies, {1: 2})
        self.assertEqual(select([original, self.second], {10: original.frames}, 1).shows, [])
        self.assertEqual(select([], {}, 1).shows, [])
        with self.assertRaises(ValueError):
            select([other], {}, 0)

    def test_limit_is_applied_after_grouping(self) -> None:
        entries = [item(show, 0.9) for show in range(1, 15)]
        entries[1] = replace(entries[1], frames=entries[0].frames)
        result = select(entries[::-1], {}, DEFAULT_LIMIT)
        self.assertEqual(result.shows, [1, *range(3, 12)])
        self.assertEqual(result.copies, {2: 1})


class CopyTests(unittest.TestCase):
    def test_shift_order_and_single_common_splash(self) -> None:
        first = frames(0, 1, 2, 3, 4, 5)
        for other in (frames(1, 2, 9, 3, 4, 8), frames(7, 8, 0, 1, 2, 3)):
            self.assertTrue(is_copy(first, other))
            self.assertTrue(is_copy(other, first))
        for other in (frames(0, 0, 0, 0, 0, 0), frames(0, 1, 2, 8, 9, 10), first[::-1]):
            self.assertFalse(is_copy(first, other))
            self.assertFalse(is_copy(other, first))

    def test_near_matches_and_unrelated_frames(self) -> None:
        reference = ((1.0, 0.0),) * 6
        for score, expected in ((0.99, True), (0.98, True), (0.97, False)):
            self.assertEqual(is_copy(reference, ((score, sqrt(1 - score**2)),) * 6), expected)
