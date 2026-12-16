"""Показ в ленте и более поздние замеры остаются различимыми."""

from dataclasses import dataclass
from datetime import datetime

from reels.domain.observation import Metric, Observation

REACTIONS = ("likes", "comments", "reposts", "shares")


@dataclass(frozen=True)
class Details:
    """Результат ограниченного поиска по коду уже подтверждённой публикации."""

    post_time: str | None = None
    post_checked_at: datetime | None = None
    post_reason: str | None = None
    profile_views: Metric | None = None
    views_checked_at: datetime | None = None
    views_reason: str | None = None
    author_index: int | None = None
    pages: int = 0
    scrolls: int = 0
    elapsed_ms: int = 0


def instant(raw: str | None) -> datetime | None:
    """Дата без часового пояса или времени не задаёт точный возраст ролика."""
    if not raw:
        return None
    try:
        stamp = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return stamp if stamp.utcoffset() is not None else None


@dataclass(frozen=True)
class Statistics:
    views: Metric | None
    views_source: str | None
    views_at: datetime | None
    published_at: str | None
    date_source: str | None
    percentages: dict[str, float | None]
    views_per_hour: float | None


def calculate(feed: Observation, feed_time: str | None, details: Details | None) -> Statistics:
    extra = details or Details()
    views = feed.views or extra.profile_views
    measured = feed.observed_at if feed.views else extra.views_checked_at
    published = extra.post_time or feed_time
    date = instant(published)
    percentages: dict[str, float | None] = {}
    for key in REACTIONS:
        metric: Metric | None = getattr(feed, key)
        percentages[key] = (
            100 * metric.value / views.value if metric and views and views.value else None
        )

    per_hour = None
    if views and date and measured and measured.utcoffset() is not None and date < measured:
        per_hour = views.value * 3600 / (measured - date).total_seconds()
    return Statistics(
        views=views,
        views_source="feed" if feed.views else "profile" if views else None,
        views_at=measured if views else None,
        published_at=published,
        date_source="post" if extra.post_time else "feed" if feed_time else None,
        percentages=percentages,
        views_per_hour=per_hour,
    )
