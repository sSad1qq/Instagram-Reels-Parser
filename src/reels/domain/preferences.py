"""Предварительный отбор по сходству кадров и подписей до распознавания речи."""

from dataclasses import dataclass
from math import fsum, sumprod
from typing import Literal

# Стартовые параметры пилота. При изменении правил меняем и их версию.
RULE_VERSION = "nearest-v1"
MIN_SCORE = 0.50
MIN_MARGIN = 0.05
CAPTION_WEIGHT = 0.25
REVIEW_LIMIT = 10

type Vector = tuple[float, ...]


@dataclass(frozen=True)
class Signature:
    frames: tuple[Vector, ...]
    caption: Vector | None


@dataclass(frozen=True)
class Example:
    capture_id: str
    positive: bool
    signature: Signature


@dataclass(frozen=True)
class Match:
    capture_id: str
    score: float


@dataclass(frozen=True)
class Decision:
    action: Literal["select", "skip", "review"]
    reason: Literal["similar", "weak", "contrast", "cold_start", "explore"]
    positive: Match | None
    negative: Match | None


def similarity(left: Signature, right: Signature) -> float:
    """Сравниваем кадры в порядке воспроизведения. Пропуск подписи не даёт штрафа."""
    pairs = zip(left.frames, right.frames, strict=True)
    score = fsum(sumprod(a, b) for a, b in pairs) / len(left.frames)
    if left.caption is not None and right.caption is not None:
        text = sumprod(left.caption, right.caption)
        score = (1 - CAPTION_WEIGHT) * score + CAPTION_WEIGHT * text
    # В базе лежат нормированные float32. Убираем погрешность на границах.
    return round(max(-1.0, min(1.0, score)), 6)


def evaluate(candidate: Signature, examples: list[Example]) -> Decision:
    """При равенстве остаётся первый пример в порядке исходных показов."""
    positive = negative = None
    for example in examples:
        score = similarity(candidate, example.signature)
        if example.positive:
            if positive is None or score > positive.score:
                positive = Match(example.capture_id, score)
        elif negative is None or score > negative.score:
            negative = Match(example.capture_id, score)

    if positive is None:
        return Decision("review", "cold_start", None, negative)
    if positive.score < MIN_SCORE:
        return Decision("skip", "weak", positive, negative)
    if negative and round(positive.score - negative.score, 6) < MIN_MARGIN:
        return Decision("skip", "contrast", positive, negative)
    return Decision("select", "similar", positive, negative)


def exploration_index(decisions: list[Decision]) -> int | None:
    """Непривычный формат должен отличаться от примеров обеих групп."""
    best = None
    smallest = MIN_SCORE
    for i, decision in enumerate(decisions):
        if decision.reason != "weak" or not decision.positive:
            continue
        score = decision.positive.score
        if decision.negative:
            score = max(score, decision.negative.score)
        if score < smallest:
            best, smallest = i, score
    return best
