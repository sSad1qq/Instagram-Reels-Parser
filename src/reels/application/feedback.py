"""Оценки владельца, уточнения и история одного Reel."""

from dataclasses import dataclass, field
from typing import Literal

RATINGS = {"yes": "Халяль", "no": "Харам", "unsure": "Не уверен"}
REASONS = {"plot": "Сюжет", "style": "Подача", "views": "Мало просмотров", "seen": "Уже видел"}
CUSTOM_REASON = "Своя причина"
REASON_LIMIT = 300
REVIEW_HINT = "Оценить ролики — /review reels"
EXAMPLE_HINT = (
    "Пришли одну прямую ссылку вида https://www.instagram.com/reel/КОД/\n"
    "Для заметки напиши /example ССЫЛКА и добавь до 300 символов после пробела."
)


@dataclass(frozen=True)
class Request:
    action: Literal["example", "reels", "feed", "history", "help"]
    code: str = field(default="", repr=False)
    note: str | None = field(default=None, repr=False)
    item_id: int = 0
    cursor: int = 0


@dataclass(frozen=True)
class Choice:
    key: str = field(repr=False)
    action: str
    # Уточнение причины относится к конкретной версии отрицательной оценки.
    revision: int = 0


@dataclass(frozen=True)
class Card:
    key: str = field(repr=False)
    code: str = field(repr=False)
    rating: str | None = None
    reason: str | None = None
    revision: int = 0
    in_review: bool = False


@dataclass(frozen=True)
class Answer:
    text: str = field(repr=False)
    card: Card | None = None
    alert: bool = False
    prompt: str | None = None
    next_after: int | None = None


def description(rating: str, reason: str | None) -> str:
    if reason == "custom":
        return RATINGS[rating] + " · " + CUSTOM_REASON.lower()
    return RATINGS[rating] + (f" · {REASONS[reason].lower()}" if reason else "")
