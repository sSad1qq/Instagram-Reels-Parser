"""Решение на первом кадре. Оценка сюжета по шести кадрам остаётся отдельной."""

from dataclasses import dataclass
from typing import Literal

from reels.domain.preferences import MIN_SCENE_MARGIN, Decision, Example, Vector, compare_scene

type Action = Literal[
    "ignored", "skip", "explore", "normal", "match", "fallback", "approved", "rejected"
]
type Tail = Literal["none", "end", "limit", "stalled", "changed", "unavailable"]

# Доля проб считается среди отклонённых сцен, а не среди всех показов.
EXPLORE_EVERY = 5
TAIL_LIMIT = 15


@dataclass(frozen=True)
class FeedResult:
    rule_id: int
    action: Action
    elapsed_ms: int
    tail: Tail = "none"
    tail_ms: int = 0


@dataclass
class FeedPolicy:
    rule_id: int
    examples: list[Example]
    skipped: int = 0
    cautious: bool = False

    def choose(self, vector: Vector | None) -> Action:
        match = compare_scene(vector, self.examples) if vector is not None else None
        if match is None:
            # Нет признаков или надёжной группы для сравнения. Остаётся проверка речи.
            return "fallback"
        if self._strong(match):
            return "match"
        assert match.scene_positive is not None and match.scene_negative is not None
        if (
            match.scene_positive >= 0.58
            and round(match.scene_positive - match.scene_negative, 6) >= -0.04
        ):
            return "normal"
        self.skipped += 1
        if self.skipped >= EXPLORE_EVERY:
            self.skipped = 0
            return "explore"
        return "skip"

    def _strong(self, match: Decision) -> bool:
        if match.action != "select":
            return False
        if not self.cautious:
            return True
        # Если ролики с уверенным совпадением часто получали «Харам», требуем двойной отрыв.
        assert match.scene_positive is not None and match.scene_negative is not None
        return round(match.scene_positive - match.scene_negative, 6) >= 2 * MIN_SCENE_MARGIN


def clip_limit(action: Action, seconds: int) -> int:
    if action == "explore":
        return min(seconds, 8)
    if action == "normal":
        return min(seconds, 15)
    return seconds
