"""Автономная проверка восстановления очереди на вымышленном показе."""

from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.sqlite.database import SCHEMA_VERSION, open_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.synthetic import synthetic_observation
from reels.application.jobs import JobSpec, LeaseLost
from reels.application.probe import Sample


def jobs_demo() -> dict[str, object]:
    feed = synthetic_observation()
    now = 0
    with TemporaryDirectory() as workdir:
        path = Path(workdir) / "demo.sqlite3"
        with open_database(path) as db:
            queue = JobQueue(db, clock_ms=lambda: now)
            queue.save_and_enqueue(
                feed.session_id, Sample(1, feed, None), stage="media", inputs={"video": "demo-1"}
            )
            first = queue.claim("media", lease_seconds=60)
            assert first is not None

        # Имитируем перерыв в работе, не заставляя пользователя ждать минуту.
        now = first.until_ms
        with open_database(path) as db:
            queue = JobQueue(db, clock_ms=lambda: now)
            second = queue.claim("media", lease_seconds=60)
            assert second is not None
            following = queue.complete(
                second,
                "frames-2",
                next_job=JobSpec("judge", feed.reel_code, {"frames": "frames-2"}),
            )
            assert following is not None
            try:
                queue.complete(first, "frames-1")
            except LeaseLost:
                late_rejected = True
            else:
                late_rejected = False
            replay = queue.enqueue(first.spec)
            return {
                "mode": "jobs-demo",
                "schema_version": SCHEMA_VERSION,
                "same_job": first.job_id == second.job_id == replay.id,
                "attempts": replay.attempts,
                "state": replay.state,
                "result_id": replay.result_id,
                "late_rejected": late_rejected,
                "next_stage": following.spec.stage,
                "next_state": following.state,
            }
