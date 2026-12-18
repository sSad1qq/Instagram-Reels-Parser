"""Подготовка локальной базы и изолированная демонстрация записи показов."""

from dataclasses import asdict, replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.sqlite.collector import verify_captures
from reels.adapters.sqlite.database import SCHEMA_VERSION, open_database, read_database
from reels.adapters.sqlite.storage import authors, counts, history, save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import Sample
from reels.domain.observation import Metric
from reels.domain.statistics import Details
from reels.runtime.paths import data_root, trial_directory


def init_storage(trial: str | None = None) -> dict[str, object]:
    path = trial_directory(data_root(), trial) / "reels.sqlite3"
    with open_database(path) as db:
        return {
            "mode": "storage-init",
            "schema_version": SCHEMA_VERSION,
            "database": str(path),
            **counts(db),
        }


def verify_storage(trial: str | None) -> dict[str, object]:
    root = trial_directory(data_root(), trial, create=False)
    with read_database(root / "reels.sqlite3") as db:
        return {
            "mode": "storage-verify",
            "schema_version": SCHEMA_VERSION,
            **counts(db),
            **verify_captures(db, root / "artifacts"),
        }


def storage_demo() -> dict[str, object]:
    feed = synthetic_observation()
    first = Sample(1, replace(feed, authors=feed.authors[:1]), None)
    later = replace(
        feed,
        position=2,
        observed_at=feed.observed_at + timedelta(hours=2),
        authors=feed.authors[1:],
        views=None,
    )
    second = Sample(
        2,
        later,
        None,
        details=Details(
            profile_views=Metric(raw="14 тыс.", value=14_000, rounded=True),
            views_checked_at=later.observed_at + timedelta(seconds=5),
            author_index=0,
        ),
    )
    with TemporaryDirectory() as workdir:
        path = Path(workdir) / "demo.sqlite3"
        with open_database(path) as db:
            save_sample(db, feed.session_id, first)
            save_sample(db, feed.session_id, second)
        with open_database(path) as db:
            replay = save_sample(db, feed.session_id, second)
            samples = history(db, feed.reel_code)
            return {
                "mode": "storage-demo",
                "schema_version": SCHEMA_VERSION,
                **counts(db),
                "authors": authors(db, feed.reel_code),
                "replay": replay,
                "history": [_summary(sample) for sample in samples],
            }


def _summary(sample: Sample) -> dict[str, object]:
    obs = sample.observation
    assert obs is not None
    stats = sample.statistics
    return {
        "position": sample.position,
        "observed_at": obs.observed_at.isoformat(),
        "views": asdict(stats.views) if stats.views else None,
        "views_source": stats.views_source,
        "views_at": stats.views_at.isoformat() if stats.views_at else None,
        "likes": obs.likes.value if obs.likes else None,
        "comments": obs.comments.value if obs.comments else None,
    }
