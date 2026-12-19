"""Запись показов, восстановление исходной карточки и истории одного Reel."""

import sqlite3
from datetime import UTC, datetime

from reels.adapters.sqlite.database import transaction
from reels.application.probe import Media, Sample
from reels.application.storage import SaveResult, needs_supplement, validate_sample
from reels.domain.observation import Metric, Observation
from reels.domain.statistics import REACTIONS, Details, best_publication_time


def _time(stamp: datetime | None) -> str | None:
    return stamp.astimezone(UTC).isoformat() if stamp else None


def _measure(
    db: sqlite3.Connection, show_id: int, field: str, at: datetime, source: str, metric: Metric
) -> None:
    db.execute(
        """INSERT INTO measurements (show_id, field, measured_at, source, raw, value, rounded)
           VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (show_id, field, _time(at), source, metric.raw, metric.value, metric.rounded),
    )


def _supplement(db: sqlite3.Connection, show_id: int, extra: Details) -> None:
    db.execute(
        """INSERT INTO detail_checks
           (show_id, post_time, post_checked_at, post_reason, views_checked_at, views_reason,
            author_index, pages, scrolls, elapsed_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            show_id,
            extra.post_time,
            _time(extra.post_checked_at),
            extra.post_reason,
            _time(extra.views_checked_at),
            extra.views_reason,
            extra.author_index,
            extra.pages,
            extra.scrolls,
            extra.elapsed_ms,
        ),
    )
    if extra.profile_views and extra.views_checked_at:
        _measure(db, show_id, "views", extra.views_checked_at, "profile", extra.profile_views)


def save_sample(db: sqlite3.Connection, session_id: str, sample: Sample) -> SaveResult:
    """Записать одну позицию целиком. Повтор события не создаёт новый показ."""
    validate_sample(session_id, sample)
    obs, media = sample.observation, sample.media
    with transaction(db):
        saved = db.execute(
            "SELECT * FROM shows WHERE session_id = ? AND position = ?",
            (session_id, sample.position),
        ).fetchone()
        if saved is not None:
            if needs_supplement(_read(db, saved), sample):
                assert sample.details is not None
                _supplement(db, saved["id"], sample.details)
                return "supplemented"
            return "unchanged"

        if obs:
            created = db.execute(
                """INSERT INTO publications (reel_code, source_url) VALUES (?, ?)
                   ON CONFLICT (reel_code) DO NOTHING""",
                (obs.reel_code, obs.source_url),
            ).rowcount
        show_id = db.execute(
            """INSERT INTO shows
               (session_id, position, reel_code, observed_at, source_url, caption, published_at,
                skip_reason, playing, different_frames, audio)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                session_id,
                sample.position,
                obs.reel_code if obs else None,
                _time(obs.observed_at) if obs else None,
                obs.source_url if obs else None,
                sample.caption,
                sample.published_at,
                sample.reason,
                media.playing if media else None,
                media.different_frames if media else None,
                media.audio if media else None,
            ),
        ).lastrowid
        if not obs:
            return "skipped"
        assert show_id is not None
        db.executemany(
            "INSERT INTO show_authors (show_id, author_index, username) VALUES (?, ?, ?)",
            ((show_id, index, name) for index, name in enumerate(obs.authors)),
        )
        for field in ("views", *REACTIONS):
            if metric := getattr(obs, field):
                _measure(db, show_id, field, obs.observed_at, "feed", metric)
        if sample.details:
            _supplement(db, show_id, sample.details)
        return "new_reel" if created else "new_show"


def _read(db: sqlite3.Connection, row: sqlite3.Row) -> Sample:
    media = None
    if row["playing"] is not None:
        different = row["different_frames"]
        media = Media(
            bool(row["playing"]), None if different is None else bool(different), row["audio"]
        )
    if row["skip_reason"] is not None:
        return Sample(row["position"], None, row["skip_reason"], media)

    key = (row["id"],)
    authors = db.execute(
        "SELECT username FROM show_authors WHERE show_id = ? ORDER BY author_index", key
    )
    check = db.execute("SELECT * FROM detail_checks WHERE show_id = ?", key).fetchone()
    metrics = {
        (m["source"], m["field"]): Metric(
            raw=m["raw"], value=m["value"], rounded=bool(m["rounded"])
        )
        for m in db.execute("SELECT * FROM measurements WHERE show_id = ?", key)
    }
    obs = Observation(
        session_id=row["session_id"],
        position=row["position"],
        observed_at=datetime.fromisoformat(row["observed_at"]),
        reel_code=row["reel_code"],
        source_url=row["source_url"],
        authors=tuple(author["username"] for author in authors),
        views=metrics.get(("feed", "views")),
        likes=metrics.get(("feed", "likes")),
        comments=metrics.get(("feed", "comments")),
        reposts=metrics.get(("feed", "reposts")),
        shares=metrics.get(("feed", "shares")),
    )
    details = None
    if check:
        post_at, views_at = check["post_checked_at"], check["views_checked_at"]
        details = Details(
            post_time=check["post_time"],
            post_checked_at=datetime.fromisoformat(post_at) if post_at else None,
            post_reason=check["post_reason"],
            profile_views=metrics.get(("profile", "views")),
            views_checked_at=datetime.fromisoformat(views_at) if views_at else None,
            views_reason=check["views_reason"],
            author_index=check["author_index"],
            pages=check["pages"],
            scrolls=check["scrolls"],
            elapsed_ms=check["elapsed_ms"],
        )
    return Sample(obs.position, obs, None, media, row["caption"], row["published_at"], details)


def load_sample(db: sqlite3.Connection, session_id: str, position: int) -> Sample | None:
    """Отсутствующую позицию можно отличить от зарегистрированного пропуска."""
    row = db.execute(
        "SELECT * FROM shows WHERE session_id = ? AND position = ?", (session_id, position)
    ).fetchone()
    return _read(db, row) if row is not None else None


def history(db: sqlite3.Connection, reel_code: str) -> list[Sample]:
    rows = db.execute(
        "SELECT * FROM shows WHERE reel_code = ? ORDER BY observed_at, id", (reel_code,)
    )
    return [_read(db, row) for row in rows]


def latest_views(db: sqlite3.Connection, reel_code: str) -> Metric | None:
    """У ручной карточки есть код Reel, у повторных показов могут быть новые замеры."""
    row = db.execute(
        """SELECT m.raw, m.value, m.rounded FROM shows s
           JOIN measurements m ON m.show_id = s.id
           WHERE s.reel_code = ? AND m.field = 'views'
           ORDER BY m.measured_at DESC, s.id DESC LIMIT 1""",
        (reel_code,),
    ).fetchone()
    if row is None:
        return None
    return Metric(raw=row["raw"], value=row["value"], rounded=bool(row["rounded"]))


def publication_time(db: sqlite3.Connection, reel_code: str) -> str | None:
    """Дата по коду Reel. Повторный показ без даты не затирает известную."""
    rows = db.execute(
        """SELECT d.post_time, s.published_at FROM shows s
           LEFT JOIN detail_checks d ON d.show_id = s.id
           WHERE s.reel_code = ? ORDER BY s.observed_at DESC, s.id DESC""",
        (reel_code,),
    )
    return best_publication_time(value for row in rows for value in row)


def authors(db: sqlite3.Connection, reel_code: str) -> list[str]:
    rows = db.execute(
        "SELECT username FROM publication_authors WHERE reel_code = ? ORDER BY username",
        (reel_code,),
    )
    return [row["username"] for row in rows]


def counts(db: sqlite3.Connection) -> dict[str, int]:
    row = db.execute(
        "SELECT (SELECT count(*) FROM publications), (SELECT count(*) FROM shows)"
    ).fetchone()
    return {"publications": row[0], "shows": row[1]}
