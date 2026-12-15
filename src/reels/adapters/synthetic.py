"""Вымышленный показ с фиксированным временем для повторяемых проверок."""

from datetime import UTC, datetime

from reels.domain.observation import Metric, Observation


def synthetic_observation() -> Observation:
    return Observation(
        session_id="demo",
        position=1,
        observed_at=datetime(2026, 1, 1, 12, 0, tzinfo=UTC),
        reel_code="Demo_01x",
        source_url="https://example.invalid/reel/Demo_01x/",
        authors=("demo_author", "demo_coauthor"),
        views=Metric(raw="12,5 тыс.", value=12_500, rounded=True),
        likes=None,
        comments=Metric(raw="0", value=0),
    )
