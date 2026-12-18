"""Дневной отбор из готовых положительных решений одного получателя."""

from dataclasses import dataclass
from math import sumprod

from reels.domain.preferences import Vector
from reels.domain.statistics import REACTIONS

RULE_VERSION = "digest-v2"
DEFAULT_LIMIT = 10
# Параметры пилота. Меняем версию при корректировке порядка или порогов.
SCORE_GAP = 0.05
FLIRT_BONUS = 0.02
AGE_FACTOR = 2
FRAME_MATCH = 0.98
MATCH_COUNT = 4

type Frames = tuple[Vector, ...]


@dataclass(frozen=True)
class Counter:
    value: int
    age_seconds: float


@dataclass(frozen=True)
class Entry:
    show: int
    example: str
    score: float
    frames: Frames
    counters: dict[str, Counter]
    adult_flirt: bool = False

    @property
    def priority(self) -> float:
        return round(self.score + (FLIRT_BONUS if self.adult_flirt else 0), 6)


@dataclass(frozen=True)
class Selection:
    shows: list[int]
    copies: dict[int, int]


def _ahead(left: Entry, right: Entry) -> bool:
    """Разрешаем обгон по первому общему счётчику только у близких кандидатов."""
    if (
        left.example != right.example
        or left.adult_flirt != right.adult_flirt
        or round(right.score - left.score, 6) > SCORE_GAP
    ):
        return False
    for name in ("views", *REACTIONS):
        a, b = left.counters.get(name), right.counters.get(name)
        if not a or not b:
            continue
        low, high = sorted((a.age_seconds, b.age_seconds))
        if low <= 0 or high > AGE_FACTOR * low:
            return False
        left_rate = a.value / a.age_seconds
        right_rate = b.value / b.age_seconds
        if left_rate != right_rate:
            return left_rate > right_rate
    return False


def _rank(entries: list[Entry]) -> list[Entry]:
    # Сравнимость по возрасту не транзитивна. Идём от порядка по содержанию,
    # не перепрыгиваем через ролик без сопоставимого замера.
    ranked: list[Entry] = []
    for entry in sorted(entries, key=lambda e: (-e.priority, e.show)):
        index = len(ranked)
        while index and _ahead(entry, ranked[index - 1]):
            index -= 1
        ranked.insert(index, entry)
    return ranked


def is_copy(left: Frames, right: Frames) -> bool:
    """Ищем общую подпоследовательность. Один кадр нельзя зачесть дважды."""
    previous = [0] * (len(right) + 1)
    for i, a in enumerate(left):
        current = [0]
        for j, b in enumerate(right):
            if sumprod(a, b) >= FRAME_MATCH:
                count = previous[j] + 1
                if count >= MATCH_COUNT:
                    return True
            else:
                count = max(previous[j + 1], current[-1])
            current.append(count)
        if current[-1] + len(left) - i - 1 < MATCH_COUNT:
            return False
        previous = current
    return False


def select(entries: list[Entry], seen: dict[int, Frames], limit: int) -> Selection:
    """Сравниваем каждый ролик с историей и уже выбранными представителями."""
    if type(limit) is not int or limit <= 0:
        raise ValueError("Размер подборки должен быть положительным")
    kept = seen.copy()
    shows: list[int] = []
    copies: dict[int, int] = {}
    for entry in _rank(entries):
        for show, frames in kept.items():
            if is_copy(entry.frames, frames):
                copies[entry.show] = show
                break
        else:
            if len(shows) < limit:
                # Остальные оригиналы останутся кандидатами на следующий день.
                kept[entry.show] = entry.frames
                shows.append(entry.show)
    return Selection(shows, copies)
