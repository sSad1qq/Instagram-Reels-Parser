import math
import unittest

from reels.domain.preferences import Example, Signature, evaluate, similarity


def clip(x: float, y: float) -> Signature:
    return Signature(((x, y),) * 6, None)


class PreferenceTests(unittest.TestCase):
    def test_no_positive_example_keeps_manual_review(self) -> None:
        candidate = clip(1, 0)
        self.assertEqual(evaluate(candidate, []).action, "review")
        decision = evaluate(candidate, [Example("neg", False, candidate)])
        self.assertEqual(decision.reason, "cold_start")
        self.assertIsNone(decision.positive)
        self.assertIsNotNone(decision.negative)

    def test_caption_is_optional_and_order_of_frames_matters(self) -> None:
        frames = ((1.0, 0.0), (0.0, 1.0)) * 3
        first = Signature(frames, (1.0, 0.0))
        self.assertEqual(similarity(first, Signature(frames, None)), 1.0)
        self.assertEqual(similarity(first, Signature(frames, (0.0, 1.0))), 0.75)
        self.assertEqual(similarity(first, Signature(frames[::-1], None)), 0.0)
        self.assertEqual(similarity(clip(1, 0), clip(-1, 0)), -1.0)

    def test_nearest_examples_on_both_sides_and_stable_tie(self) -> None:
        candidate = clip(1, 0)
        pool = [
            Example("other", True, clip(0, 1)),
            Example("first", True, candidate),
            Example("second", True, candidate),
            Example("far", False, clip(-1, 0)),
            Example("close", False, clip(0.8, 0.6)),
        ]
        decision = evaluate(candidate, pool)
        self.assertEqual(decision.action, "select")
        assert decision.positive and decision.negative
        self.assertEqual(decision.positive.capture_id, "first")
        self.assertEqual(decision.negative.capture_id, "close")
        self.assertEqual(decision.negative.score, 0.8)
        pool.append(Example("opposite", False, candidate))
        self.assertEqual(evaluate(candidate, pool).reason, "contrast")

    def test_thresholds_are_inclusive_without_rounding_away_margin(self) -> None:
        candidate = clip(1, 0)

        def at(score: float, positive: bool) -> Example:
            return Example(str(score), positive, clip(score, math.sqrt(1 - score**2)))

        self.assertEqual(evaluate(candidate, [at(0.499, True)]).reason, "weak")
        self.assertEqual(evaluate(candidate, [at(0.50, True)]).action, "select")
        self.assertEqual(evaluate(candidate, [at(0.7, True), at(0.65, False)]).action, "select")
        self.assertEqual(evaluate(candidate, [at(0.7, True), at(0.651, False)]).action, "skip")
