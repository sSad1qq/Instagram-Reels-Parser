"""Предварительный отбор по сходству кадров и подписей до распознавания речи."""

import re
from collections.abc import Iterable
from dataclasses import dataclass
from heapq import nlargest
from math import fsum, sumprod
from typing import Literal

# Стартовые параметры пилота. При изменении правил меняем и их версию.
RULE_VERSION = "scenes-v2"
ENGLISH_RULE_VERSION = RULE_VERSION + "-en-v1"
ENGLISH_FOCUS = "english-interaction"
INNUENDO_RULE_VERSION = RULE_VERSION + "-en-innuendo-v1"
ENGLISH_RULES = {
    ENGLISH_FOCUS: ENGLISH_RULE_VERSION,
    "english-innuendo": INNUENDO_RULE_VERSION,
}
FOCUSES = ("examples", "interaction", *ENGLISH_RULES)
MIN_SCORE = 0.50
MIN_MARGIN = 0.05
CAPTION_WEIGHT = 0.25
REVIEW_LIMIT = 10
SCENE_NEIGHBORS = 3
MIN_SCENE_SCORE = 0.65
MIN_SCENE_MARGIN = 0.02

type Vector = tuple[float, ...]


@dataclass(frozen=True)
class InteractionGuide:
    """Число положительных примеров с упоминанием темы. Тема не задаёт правило."""

    annotated: int
    dialogue: int
    interaction: int
    subtext: int


def interaction_guide(notes: Iterable[str]) -> InteractionGuide:
    texts = [" ".join(note.casefold().replace("ё", "е").split()) for note in notes if note.strip()]

    def mentions(pattern: str) -> int:
        return sum(bool(re.search(pattern, text)) for text in texts)

    return InteractionGuide(
        len(texts),
        mentions(r"\b(?:диалог|разговор|бесед|общени|общаю|dialogue|conversation)\w*"),
        mentions(r"\b(?:взаимодейств|реакци|обмен реплик|interaction|reaction)\w*"),
        mentions(r"\b(?:флирт|заигрыв|подтекст|flirt|innuendo)\w*"),
    )


@dataclass(frozen=True)
class Signature:
    frames: tuple[Vector, ...]
    caption: Vector | None
    scene: Vector | None = None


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
    scene_positive: float | None = None
    scene_negative: float | None = None


def similarity(left: Signature, right: Signature) -> float:
    """Сравниваем кадры в порядке воспроизведения. Пропуск подписи не даёт штрафа."""
    pairs = zip(left.frames, right.frames, strict=True)
    score = fsum(sumprod(a, b) for a, b in pairs) / len(left.frames)
    if left.caption is not None and right.caption is not None:
        text = sumprod(left.caption, right.caption)
        score = (1 - CAPTION_WEIGHT) * score + CAPTION_WEIGHT * text
    # В базе лежат нормированные float32. Убираем погрешность на границах.
    return round(max(-1.0, min(1.0, score)), 6)


def _scene_matches(scene: Vector, examples: list[Example], positive: bool) -> list[Match]:
    matches = (
        Match(example.capture_id, round(max(-1.0, min(1.0, sumprod(scene, other))), 6))
        for example in examples
        if example.positive == positive and (other := example.signature.scene) is not None
    )
    return nlargest(SCENE_NEIGHBORS, matches, key=lambda match: match.score)


def compare_scene(scene: Vector, examples: list[Example]) -> Decision | None:
    # Не смешиваем разные шкалы и не теряем контрпримеры без вектора сцены.
    if any(example.signature.scene is None for example in examples):
        return None
    good = _scene_matches(scene, examples, True)
    bad = _scene_matches(scene, examples, False)
    if min(len(good), len(bad)) < SCENE_NEIGHBORS:
        return None
    positive = fsum(match.score for match in good) / SCENE_NEIGHBORS
    negative = fsum(match.score for match in bad) / SCENE_NEIGHBORS
    # В карточку отдаём конкретные ближайшие примеры с их собственными баллами.
    scores = (good[0], bad[0], round(positive, 6), round(negative, 6))
    if round(positive, 6) < MIN_SCENE_SCORE:
        return Decision("skip", "weak", *scores)
    if round(positive - negative, 6) < MIN_SCENE_MARGIN:
        return Decision("skip", "contrast", *scores)
    return Decision("select", "similar", *scores)


def plausible_scene(scene: Vector, examples: list[Example]) -> bool:
    """По одному кадру отбрасываем лишь явные промахи. Полная проверка не меняется."""
    match = compare_scene(scene, examples)
    if match is None:
        return True
    assert match.scene_positive is not None and match.scene_negative is not None
    return (
        match.scene_positive >= 0.58
        and round(match.scene_positive - match.scene_negative, 6) >= -0.02
    )


def evaluate(candidate: Signature, examples: list[Example]) -> Decision:
    """При равенстве остаётся первый пример в порядке исходных показов."""
    if candidate.scene is not None:
        by_scene = compare_scene(candidate.scene, examples)
        if by_scene:
            return by_scene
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
    smallest = 1.0
    for i, decision in enumerate(decisions):
        if decision.reason != "weak" or not decision.positive:
            continue
        if decision.scene_positive is not None and decision.scene_negative is not None:
            score = max(decision.scene_positive, decision.scene_negative) / MIN_SCENE_SCORE
        else:
            score = decision.positive.score
            if decision.negative:
                score = max(score, decision.negative.score)
            score /= MIN_SCORE
        if score < smallest:
            best, smallest = i, score
    return best
