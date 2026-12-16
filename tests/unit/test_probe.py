import unittest
from dataclasses import replace
from datetime import UTC, datetime

from reels.application.probe import Card, Media, Sample, Verdict, bind, summary
from reels.domain.observation import Metric


class ProbeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.first = Card(
            1,
            "AbC",
            "https://www.instagram.com/reel/AbC/",
            ("test", "friend"),
            likes=Metric(raw="0", value=0),
            views=Metric(raw="1K", value=1000, rounded=True),
        )
        self.media = Media(True, True, "decoded")
        self.at = datetime.now(UTC)

    def test_inconsistent_capture_never_gets_attached_to_a_publication(self) -> None:
        for other in (
            replace(self.first, conflict=True),
            replace(self.first, element=2),
            replace(self.first, code="abc"),
            replace(self.first, authors=("someone_else",)),
            replace(self.first, caption="другая подпись"),
        ):
            result = bind("session", 1, self.at, self.first, other, self.media)
            self.assertIsNone(result.observation)
            self.assertTrue(result.reason)
        for card in (replace(self.first, code=None), replace(self.first, authors=())):
            self.assertIsNone(bind("s", 1, self.at, card, card, self.media).observation)

    def test_no_playback_does_not_confirm_a_reel(self) -> None:
        stopped = Media(False, False, "unknown")
        self.assertIsNone(bind("s", 1, self.at, self.first, self.first, stopped).observation)

    def test_threshold_requires_complete_real_review_with_no_wrong_links(self) -> None:
        samples = [bind("s", n, self.at, self.first, self.first, self.media) for n in range(1, 51)]
        verified: dict[int, Verdict] = {n: "correct" for n in range(1, 49)}
        self.assertFalse(summary(samples[:48], verified, True)["matching_passed"])
        self.assertFalse(summary(samples, verified, True)["matching_passed"])
        self.assertFalse(
            summary(samples, {**verified, 49: "correct", 50: "wrong"}, True)["matching_passed"]
        )
        samples[48:] = [Sample(49, None, "пропуск"), Sample(50, None, "пропуск")]
        result = summary(samples, verified, True)
        self.assertTrue(result["matching_passed"])
        self.assertEqual(result["skipped"], 2)
        self.assertNotIn("AbC", str(result))
        self.assertNotIn("friend", str(result))
        self.assertEqual(
            result["metrics"],
            {
                "views": {"exact": 0, "missing": 0, "rounded": 48},
                "likes": {"exact": 48, "missing": 0, "rounded": 0},
                "comments": {"exact": 0, "missing": 48, "rounded": 0},
                "reposts": {"exact": 0, "missing": 48, "rounded": 0},
                "shares": {"exact": 0, "missing": 48, "rounded": 0},
            },
        )
        with self.assertRaises(ValueError):
            summary(samples, {**verified, 49: "correct"}, True)

    def test_only_consecutive_positions_from_one_session(self) -> None:
        first = bind("s", 1, self.at, self.first, self.first, self.media)
        with self.assertRaises(ValueError):
            summary([first, first], {}, None)
        with self.assertRaises(ValueError):
            summary([first, bind("t", 2, self.at, self.first, self.first, self.media)], {}, None)
