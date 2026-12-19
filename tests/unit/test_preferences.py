import math
import unittest
from dataclasses import replace

from reels.domain.preferences import (
    Example,
    InteractionGuide,
    Signature,
    evaluate,
    exploration_index,
    interaction_guide,
    plausible_scene,
    similarity,
)


def clip(x: float, y: float) -> Signature:
    return Signature(((x, y),) * 6, None)


class PreferenceTests(unittest.TestCase):
    def test_summary_counts_each_annotated_example_once_per_topic(self) -> None:
        self.assertEqual(
            interaction_guide(["Диалог, разговор и реакции", "Взаимодействие", "  ", "Флирт"]),
            InteractionGuide(3, 1, 2, 1),
        )

    def test_scene_consensus_can_overrule_a_single_neighbor_on_either_side(self) -> None:
        target = replace(clip(1, 0), scene=(1.0, 0.0))

        def pool(positive: bool, scores: list[float]) -> list[Example]:
            return [
                Example(
                    f"{positive}-{i}",
                    positive,
                    replace(clip(1, 0), scene=(score, math.sqrt(1 - score**2))),
                )
                for i, score in enumerate(scores)
            ]

        good = pool(True, [0.8, 0.8, 0.8, 0.1])
        bad = pool(False, [0.85, 0.68, 0.66])
        self.assertTrue(plausible_scene((1.0, 0.0), good + bad))
        self.assertTrue(plausible_scene((1.0, 0.0), pool(True, [0.72] * 3) + bad))
        self.assertFalse(plausible_scene((1.0, 0.0), pool(True, [0.64] * 3) + bad))
        self.assertTrue(plausible_scene((1.0, 0.0), good[:1] + bad))
        found = evaluate(target, good + bad)
        self.assertEqual(found.action, "select")
        self.assertEqual((found.scene_positive, found.scene_negative), (0.8, 0.73))
        assert found.positive and found.negative
        self.assertEqual(found.positive.capture_id, "True-0")
        self.assertEqual(found.negative.score, 0.85)
        self.assertEqual(evaluate(target, pool(True, [0.95, 0.61, 0.6]) + bad).reason, "contrast")
        self.assertEqual(evaluate(target, pool(True, [0.8, 0.5, 0.6]) + bad).reason, "weak")
        self.assertEqual(evaluate(target, pool(True, [0.75] * 3) + bad).action, "select")
        self.assertIsNone(evaluate(target, good + bad[:2]).scene_positive)
        self.assertIsNone(evaluate(clip(1, 0), good + bad).scene_negative)
        self.assertIsNone(
            evaluate(target, good + bad + [Example("old", False, clip(1, 0))]).scene_positive
        )
        self.assertEqual(evaluate(target, bad).reason, "cold_start")
        weak = evaluate(target, pool(True, [0.6] * 3) + pool(False, [0.5] * 3))
        self.assertEqual(exploration_index([weak]), 0)
        self.assertIsNone(exploration_index([replace(weak, scene_negative=0.7)]))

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
