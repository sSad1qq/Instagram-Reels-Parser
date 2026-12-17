import unittest

from reels.application.jobs import JobSpec, retry_at


class JobRuleTests(unittest.TestCase):
    def test_only_named_identifiers_and_versions_go_into_inputs(self) -> None:
        first = JobSpec("media", "Reel", {"video": "A", "version": "2"})
        reordered = JobSpec("media", "Reel", {"version": "2", "video": "A"})
        self.assertEqual(first.encoded_inputs(), reordered.encoded_inputs())
        for inputs in ({}, {"id": " "}, {"": "A"}, {"file": "/private/file.mp4"}):
            with self.subTest(inputs=inputs), self.assertRaises(ValueError):
                JobSpec("media", "Reel", inputs).encoded_inputs()

    def test_retry_delays_grow_and_stop_after_three_attempts(self) -> None:
        with self.assertRaises(ValueError):
            retry_at(100, 0)
        self.assertEqual(retry_at(100, 1), 30_100)
        self.assertEqual(retry_at(100, 2), 60_100)
        self.assertIsNone(retry_at(100, 3))
