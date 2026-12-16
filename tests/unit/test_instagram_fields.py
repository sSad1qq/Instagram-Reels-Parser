import unittest

from reels.adapters.instagram.fields import parse_metric, reel_code
from reels.domain.observation import Metric


class FieldTests(unittest.TestCase):
    def test_only_publication_links_are_identifiers(self) -> None:
        for path in [
            "/reels/Ab_-0/",
            "/user.2/reel/Ab_-0/?utm_source=ig_web",
            "https://instagram.com/reel/Ab_-0",
            "https://www.instagram.com/reels/Ab_-0/#comments",
        ]:
            with self.subTest(path=path):
                self.assertEqual(reel_code(path), "Ab_-0")
        for path in [
            "/reels/audio/98765/",
            "/reels/audio/",
            "/reels/",
            "/user.2/",
            "/p/ab/",
            "/reel/code/comment/",
            "//other.invalid/reel/code",
            "https://www.instagram.com.invalid/reel/ab",
            "https://www.instagram.com@other.invalid/reel/ab",
            "https://[broken",
            "blob:https://www.instagram.com/video",
            "/reel/a%20b/",
        ]:
            with self.subTest(path=path):
                self.assertIsNone(reel_code(path))

    def test_visible_metrics(self) -> None:
        for raw, value, rounded in [
            ("0", 0, False),
            ("1,001", 1001, False),
            ("1\u202f235\u202f000", 1235000, False),
            ("12,5 тыс.", 12500, True),
            ("1.2M", 1200000, True),
            ("3 млн", 3000000, True),
            ("21K", 21000, True),
        ]:
            with self.subTest(raw=raw):
                self.assertEqual(parse_metric(raw), Metric(raw=raw, value=value, rounded=rounded))

    def test_unknown_values_are_not_zero(self) -> None:
        for raw in [None, "", "Нравится", "Comments", "—", "12,3", "12 34", "98 и другие", "-1"]:
            with self.subTest(raw=raw):
                self.assertIsNone(parse_metric(raw))
