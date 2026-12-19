"""Ограниченная проверка ленты. Решение о верности требует отдельной сверки."""

from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Literal

from reels.domain.observation import Metric, Observation
from reels.domain.statistics import REACTIONS, Details, Statistics, calculate

TARGET = 50
FRAME_COUNT = 6
Verdict = Literal["correct", "wrong"]
Audio = Literal["decoded", "track", "unknown"]


@dataclass(frozen=True)
class Card:
    """Снимок карточки. Номер элемента существует только внутри страницы."""

    element: int
    code: str | None
    url: str
    authors: tuple[str, ...]
    caption: str | None = None
    published_at: str | None = None
    likes: Metric | None = None
    comments: Metric | None = None
    views: Metric | None = None
    conflict: bool = False
    reposts: Metric | None = None
    shares: Metric | None = None
    ai_label: str | None = None


@dataclass(frozen=True)
class Media:
    playing: bool
    different_frames: bool | None
    audio: Audio


@dataclass(frozen=True)
class Sample:
    position: int
    observation: Observation | None
    reason: str | None
    media: Media | None = None
    caption: str | None = None
    published_at: str | None = None
    details: Details | None = None

    @property
    def statistics(self) -> Statistics:
        if not self.observation:
            raise ValueError("Нет подтверждённой публикации")
        return calculate(self.observation, self.published_at, self.details)


def rejection(first: Card, last: Card) -> str | None:
    if first.element != last.element or first.code != last.code:
        return "смена карточки"
    if first.conflict or last.conflict:
        return "противоречивые ссылки"
    if not first.code:
        return "нет ссылки на публикацию"
    if not first.authors or not last.authors:
        return "нет видимого автора"
    if first.authors != last.authors:
        return "смена автора"
    if (first.caption, first.published_at) != (last.caption, last.published_at):
        return "изменились данные публикации"
    return None


def bind(
    session_id: str,
    position: int,
    observed_at: datetime,
    first: Card,
    last: Card,
    media: Media,
) -> Sample:
    reason = rejection(first, last)
    if reason or not last.code:
        return Sample(position, None, reason)
    if not media.playing:
        return Sample(position, None, "нет воспроизведения", media)
    observation = Observation(
        session_id=session_id,
        position=position,
        observed_at=observed_at,
        reel_code=last.code,
        source_url=last.url,
        authors=last.authors,
        views=last.views,
        likes=last.likes,
        comments=last.comments,
        reposts=last.reposts,
        shares=last.shares,
    )
    return Sample(position, observation, None, media, last.caption, last.published_at)


def summary(
    samples: Sequence[Sample],
    verdicts: dict[int, Verdict],
    restart: bool | None,
) -> dict[str, object]:
    """Агрегаты не включают авторов, коды роликов, подписи и ссылки."""
    if len(samples) > TARGET or any(row.position != i for i, row in enumerate(samples, 1)):
        raise ValueError("Нарушена последовательность показов")
    accepted = {s.position: s for s in samples if s.observation is not None}
    if not verdicts.keys() <= accepted.keys() or not set(verdicts.values()) <= {"correct", "wrong"}:
        raise ValueError("Недопустимый результат сверки")
    if len({s.observation.session_id for s in accepted.values() if s.observation}) > 1:
        raise ValueError("Нельзя объединять разные сессии")
    checked = Counter(verdicts.values())
    pending = len(accepted) - len(verdicts)
    passed = (
        len(samples) == TARGET
        and pending == 0
        and checked["correct"] >= 48
        and checked["wrong"] == 0
    )
    fields: dict[str, dict[str, int]] = {}
    calculated = [s.statistics for s in accepted.values()]
    details = [s.details for s in accepted.values() if s.details]
    for key in ("views", *REACTIONS):
        values = (
            [c.views for c in calculated]
            if key == "views"
            else [getattr(row.observation, key) for row in accepted.values()]
        )
        fields[key] = {
            "exact": sum(m is not None and not m.rounded for m in values),
            "rounded": sum(m is not None and m.rounded for m in values),
            "missing": values.count(None),
        }
    media = [row.media for row in samples if row.media]
    return {
        "shows": len(samples),
        "unique_reels": len({s.observation.reel_code for s in samples if s.observation}),
        "skipped": len(samples) - len(accepted),
        "reasons": dict(Counter(s.reason for s in samples if s.reason)),
        "unreviewed": pending,
        "correct": checked["correct"],
        "wrong": checked["wrong"],
        "matching_passed": passed,
        "restart_ok": restart,
        "metrics": fields,
        "captions": sum(bool(s.caption) for s in accepted.values()),
        "publication_dates": sum(bool(c.published_at) for c in calculated),
        "view_sources": dict(Counter(c.views_source for c in calculated if c.views_source)),
        "date_sources": dict(Counter(c.date_source for c in calculated if c.date_source)),
        "calculated": {
            **{
                f"{key}_pct": sum(c.percentages[key] is not None for c in calculated)
                for key in REACTIONS
            },
            "views_per_hour": sum(c.views_per_hour is not None for c in calculated),
            "complete": sum(
                c.views_per_hour is not None and None not in c.percentages.values()
                for c in calculated
            ),
        },
        "extended": {
            "checked": len(details),
            "pages": sum(d.pages for d in details),
            "scrolls": sum(d.scrolls for d in details),
            "total_ms": sum(d.elapsed_ms for d in details),
            "median_ms": median(d.elapsed_ms for d in details) if details else None,
            "views_missing": dict(Counter(d.views_reason for d in details if d.views_reason)),
            "date_missing": dict(Counter(d.post_reason for d in details if d.post_reason)),
        },
        "media_checked": len(media),
        "playing": sum(m.playing for m in media),
        "different_frames": sum(m.different_frames is True for m in media),
        "frames_unknown": sum(m.different_frames is None for m in media),
        "audio": dict(Counter(m.audio for m in media)),
    }
