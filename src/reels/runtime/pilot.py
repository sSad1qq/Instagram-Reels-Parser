"""Проверка сквозного пути с вымышленными данными и отдельной временной базой."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.instagram.fields import reel_url
from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.control import process_choice
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.runtime import next_session
from reels.adapters.synthetic import synthetic_observation
from reels.application.collector import Capture, Limits, MediaFile
from reels.application.feedback import Choice
from reels.application.judge import Candidate
from reels.application.media import FRAME_VECTOR_SIZE, Features, Source, Transcript, pack_vector
from reels.application.probe import FRAME_COUNT, Media, Sample
from reels.runtime.bot import Settings
from reels.runtime.config import Config, Location, Permissions
from reels.runtime.scheduler import tick
from reels.runtime.workers import collect_session, process_judge, process_media


def _show(session: str, position: int, code: str) -> Capture:
    obs = replace(
        synthetic_observation(),
        session_id=session,
        position=position,
        reel_code=code,
        source_url=reel_url(code),
    )
    sample = Sample(position, obs, None, Media(True, True, "unknown"))
    files = tuple(
        MediaFile(i, 100 * i, b"\xff\xd8" + bytes([i, position]) + b"\xff\xd9")
        for i in range(1, FRAME_COUNT + 1)
    )
    return Capture(sample, files)


def _features(source: Source) -> Features:
    # Сходство 0,8 проходит фильтр. Точная копия примера не попадёт в подборку.
    axis = source.frames[0].path.read_bytes()[3]
    pair = [1.0, 0.0] if axis == 1 else [0.8, 0.6]
    vector = pack_vector(pair + [0.0] * (FRAME_VECTOR_SIZE - 2))
    return Features({f.number: vector for f in source.frames}, None, 0, False)


class _Answer:
    def check_login(self) -> None:
        pass

    def evaluate(self, candidate: Candidate, images: tuple[bytes, ...], model: str) -> bytes:
        return json.dumps(
            {
                "reel_code": candidate.reel_code,
                "decision": "подходит",
                "reason": "Тестовый кадр похож на отмеченный пример.",
                "frames": [{"number": 1, "time_ms": 100}],
                "quotes": [],
                "missing": [],
            }
        ).encode()


def demo(*, recovery: bool = False) -> dict[str, object]:
    config = Config(
        collection_enabled=True,
        session_size=2,
        collect_at=("21:00",),
        digest_at="22:00",
        daily_calls=1,
    )
    before = datetime(2026, 12, 18, 18, 30, tzinfo=UTC)
    with TemporaryDirectory() as work:
        loc = Location(Path(work).resolve() / "source", "demo")
        loc.data.mkdir(parents=True)
        loc.initialize()
        Settings("", 7, "demo").save(loc.root / "telegram.json")
        tick(loc, config, Permissions(), "demo", now=before)
        with open_database(loc.database) as db:
            pending = next_session(db)
            assert pending
            _, session, size, offset = pending
            store = CollectorStore(db, loc.data, Limits())
            shows = iter((_show(session, 1, "Example13"), _show(session, 2, "New13")))
            collect_session(store, session, size, offset, shows, config, lambda: True)
            feedback = Feedback(db, 7)
            feedback.add("Example13", "example")
            card = feedback.card("Example13")
            feedback.bind(card, 23, 1)
            process_choice(db, 23, 1, 7, 1, Choice(card.key, "yes"))
            queue = JobQueue(db)
            for _ in range(2):
                process_media(
                    queue,
                    store.folder,
                    7,
                    config,
                    "demo",
                    _features,
                    lambda clip: Transcript("unavailable"),
                )
            process_judge(queue, store.folder, 7, config, "demo", _Answer(), lambda: True)
        # За время сна пропущено время сборки, календарный день уже сменился.
        for hours in (3, 4):
            tick(loc, config, Permissions(), "demo", now=before + timedelta(hours=hours))
        if recovery:
            return _recover(loc)
        with open_database(loc.database) as db:
            result = {
                "shows": db.execute("SELECT count(*) FROM shows").fetchone()[0],
                "judgments": db.execute("SELECT count(*) FROM judgments").fetchone()[0],
                "days": [row[0] for row in db.execute("SELECT day FROM digests")],
                "cards": db.execute(
                    "SELECT count(*) FROM deliveries WHERE state='pending'"
                ).fetchone()[0],
                "attempts": db.execute("SELECT count(*) FROM delivery_attempts").fetchone()[0],
            }
            return {
                **result,
                "ok": result
                == {
                    "shows": 2,
                    "judgments": 1,
                    "days": ["2026-12-18"],
                    "cards": 1,
                    "attempts": 0,
                },
            }


def _recover(loc: Location) -> dict[str, object]:
    from reels.runtime.recovery import backup, restore, verify

    with open_database(loc.database) as db:
        # Процесс потерян после фиксации sending. Настоящего запроса не будет.
        Outbox(db, 7).claim()
        store = CollectorStore(db, loc.data, Limits())
        store.save("unfinished", _show("unfinished", 1, "New14"))
        lease = JobQueue(db).claim("media", lease_seconds=60)
        assert lease
        db.execute("UPDATE jobs SET lease_until_ms=0 WHERE id=?", (lease.job_id,))

    archive = loc.root.parent / "archive"
    backup(loc, archive)
    report = restore(archive, loc.root.parent / "restored", loc.root)
    # Повреждаем только собственную временную копию после удачного восстановления.
    (archive / "artifacts" / lease.spec.inputs["capture"] / "1.jpg").unlink()
    missing_detected = False
    try:
        verify(archive)
    except ValueError:
        missing_detected = True
    result = {
        key: report[key] for key in ("blocked", "expired", "interrupted", "deliveries", "files")
    }
    return {
        **result,
        "missing_detected": missing_detected,
        "ok": missing_detected
        and result
        == {
            "blocked": True,
            "expired": 1,
            "interrupted": 1,
            "deliveries": {"unknown": 1},
            "files": 18,
        },
    }
