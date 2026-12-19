"""Карточка одобренного показа и ручная сверка попыток доставки."""

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Literal

from reels.application.probe import Sample
from reels.application.text import publication_line, views_line

State = Literal["pending", "sending", "sent", "failed", "unknown"]
Outcome = Literal["sent", "rate_limited", "rejected", "unknown", "interrupted"]
Decision = Literal["sent", "retry"]
PAGE_SIZE = 5


@dataclass(frozen=True)
class Delivery:
    id: int
    recipient_id: int = field(repr=False)
    reel_code: str
    text: str = field(repr=False)
    state: State
    attempts: int
    available_at_ms: int | None
    message_id: int | None
    confirmed_by_owner: bool


@dataclass(frozen=True)
class Review:
    action: Literal["list", "sent", "retry", "help"] = "list"
    key: str = ""
    after: int = 0


def parse_review(arguments: str) -> Review:
    """Решение относится к конкретной попытке, даже после повторной сверки."""
    match arguments.split():
        case []:
            return Review()
        case [after] if re.fullmatch(r"[0-9]{1,18}", after):
            return Review(after=int(after))
        case ["sent", key] if re.fullmatch(r"[0-9a-f]{10}", key):
            return Review("sent", key)
        case ["retry", key] if re.fullmatch(r"[0-9a-f]{10}", key):
            return Review("retry", key)
        case _:
            return Review("help")


def _line(text: str, limit: int) -> str:
    # Не даём подписи подменить соседние строки или направление текста.
    clean = " ".join(text.split())
    clean = "".join(c for c in clean if unicodedata.category(c) not in ("Cc", "Cf", "Cs")).strip()
    return clean if len(clean) <= limit else clean[: limit - 1].rstrip() + "…"


def card_text(
    sample: Sample, reason: str, trial: str | None, *, published_at: str | None = None
) -> str:
    obs = sample.observation
    if not obs:
        raise ValueError("Нужен подтверждённый показ")
    why = _line(reason, 501)
    if not why or len(why) > 500:
        raise ValueError("Укажите причину отбора длиной от 1 до 500 символов")
    stats = sample.statistics
    authors = _line(", ".join(obs.authors), 120)
    lines = [f"Тест · {trial}"] if trial else []
    lines.append("🎬 Reel" + (f" · {authors}" if authors else ""))
    # Начало сообщения сохраняется при сокращении длинной подписи к видео.
    lines.append(views_line(stats.views))
    lines.append(publication_line(published_at or stats.published_at))
    if caption := _line(sample.caption or "", 350):
        lines.extend(("", caption))
    metrics = []
    for label, metric in (
        ("Лайки", obs.likes),
        ("Комментарии", obs.comments),
        ("Репосты", obs.reposts),
        ("Отправки", obs.shares),
    ):
        if metric is not None:
            value = f"{metric.value:,}".replace(",", " ")
            metrics.append(f"{label} {'≈' if metric.rounded else '—'} {value}")
    if metrics:
        lines.extend(("", *metrics))
    lines.extend(("", "Почему выбран", why))
    return "\n".join(lines)


@dataclass(frozen=True)
class ReviewItem:
    id: int
    attempt: int
    url: str
    outcome: str
    key: str


def review_text(items: list[ReviewItem], command: str) -> str:
    if not items:
        return "Нет отправок, которые нужно сверить."
    lines = ["Проверь, есть ли карточка в чате. Повтор разрешай только при её отсутствии."]
    for item in items[:PAGE_SIZE]:
        reason = {
            "rejected": "Telegram отклонил запрос. Сначала устрани причину.",
            "interrupted": "Отправитель остановился во время запроса.",
            "unknown": "Подтверждение не получено.",
        }[item.outcome]
        lines.extend(("", f"№{item.id} · попытка {item.attempt} · {reason}", item.url))
        if item.outcome != "rejected":
            lines.append(f"Получил — {command} sent {item.key}")
        lines.append(f"Разрешить повтор — {command} retry {item.key}")
    if len(items) > PAGE_SIZE:
        lines.extend(("", f"Дальше — {command} {items[PAGE_SIZE - 1].id}"))
    return "\n".join(lines)
