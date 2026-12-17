import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from reels.adapters.sqlite.database import open_database, transaction
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.storage import counts, save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.jobs import JobSpec, Lease, LeaseLost
from reels.application.probe import Sample


class JobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "jobs.sqlite3"
        self.db = self.enterContext(open_database(self.path))
        self.now = 1000
        self.queue = JobQueue(self.db, clock_ms=lambda: self.now)
        self.feed = synthetic_observation()
        self.first = Sample(1, self.feed, None)
        save_sample(self.db, self.feed.session_id, self.first)
        self.media = JobSpec("media", self.feed.reel_code, {"video": "A", "version": "1"})
        self.judge = JobSpec("judge", self.feed.reel_code, {"frames": "B"})

    def claim(self, stage: str = "media") -> Lease:
        lease = self.queue.claim(stage, lease_seconds=10)
        assert lease is not None
        self.assertFalse(self.db.in_transaction)
        return lease

    def test_replays_across_shows_and_restarts_reuse_result(self) -> None:
        job = self.queue.enqueue(self.media)
        lease = self.claim()
        self.assertEqual(self.queue.enqueue(self.media).state, "running")
        self.queue.complete(lease, "frames")
        with open_database(self.path) as db:
            queue = JobQueue(db, clock_ms=lambda: self.now)
            later = replace(self.feed, position=2, views=None, authors=("someone_else",))
            saved, replay = queue.save_and_enqueue(
                self.feed.session_id,
                Sample(2, later, None),
                stage="media",
                inputs={"version": "1", "video": "A"},
            )
            assert replay is not None
            self.assertEqual(saved, "new_show")
            self.assertEqual(
                (replay.id, replay.state, replay.result_id), (job.id, "done", "frames")
            )
            self.assertIsNone(queue.claim("media", lease_seconds=10))
            self.assertFalse(queue.requeue(job.id))
            self.assertEqual(counts(db), {"publications": 1, "shows": 2})

    def test_job_identity_includes_stage_code_case_and_inputs(self) -> None:
        other = replace(self.feed, reel_code=self.feed.reel_code.lower(), position=2)
        save_sample(self.db, other.session_id, Sample(2, other, None))
        specs = [
            self.media,
            replace(self.media, reel_code=other.reel_code),
            replace(self.media, stage="speech"),
            replace(self.media, inputs={"video": "A", "version": "2"}),
        ]
        ids = [self.queue.enqueue(spec).id for spec in specs]
        self.assertEqual(len(set(ids)), 4)
        self.assertEqual(self.claim("speech").job_id, ids[2])
        self.assertEqual(self.claim().job_id, ids[0])
        self.assertEqual(self.claim().job_id, ids[1])
        self.assertEqual(self.claim().job_id, ids[3])
        with self.assertRaises(sqlite3.IntegrityError):
            self.queue.enqueue(replace(self.media, reel_code="missing"))

    def test_skip_has_no_job_and_failed_enqueue_rolls_back_new_show(self) -> None:
        saved = self.queue.save_and_enqueue(
            "other", Sample(1, None, "нет ссылки"), stage="media", inputs={}
        )
        self.assertEqual(saved, ("skipped", None))
        self.db.execute(
            """CREATE TEMP TRIGGER stop_job BEFORE INSERT ON jobs
               BEGIN SELECT RAISE(ABORT, 'stop'); END"""
        )
        later = replace(self.feed, position=2, reel_code="Another")
        with self.assertRaises(sqlite3.IntegrityError):
            self.queue.save_and_enqueue(
                later.session_id, Sample(2, later, None), stage="media", inputs={"video": "X"}
            )
        self.assertEqual(counts(self.db), {"publications": 1, "shows": 2})
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))

    def test_concurrent_enqueue_returns_one_id(self) -> None:
        start = Barrier(2, timeout=5)

        def enqueue() -> int:
            with open_database(self.path) as db:
                start.wait()
                return JobQueue(db).enqueue(self.media).id

        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(enqueue) for _ in range(2)]
            self.assertEqual(len({attempt.result() for attempt in attempts}), 1)

    def test_next_job_failure_rolls_back_result_and_completion(self) -> None:
        job = self.queue.enqueue(self.media)
        lease = self.claim()
        self.db.execute("CREATE TEMP TABLE results (id TEXT)")
        self.db.execute(
            """CREATE TEMP TRIGGER stop_next BEFORE INSERT ON jobs
               WHEN NEW.stage = 'judge' BEGIN SELECT RAISE(ABORT, 'stop'); END"""
        )
        with self.assertRaises(sqlite3.IntegrityError), transaction(self.db):
            self.db.execute("INSERT INTO results VALUES ('B')")
            self.queue.complete(lease, "B", next_job=self.judge)
        self.assertEqual(self.db.execute("SELECT * FROM results").fetchall(), [])
        self.assertEqual(self.queue.get(job.id).state, "running")
        self.assertIsNone(self.queue.get(job.id).result_id)
        self.assertIsNone(self.queue.claim("judge", lease_seconds=10))

        self.db.execute("DROP TRIGGER stop_next")
        with self.assertRaises(ValueError):
            self.queue.complete(lease, "B", next_job=replace(self.judge, reel_code="foreign"))
        with transaction(self.db):
            self.db.execute("INSERT INTO results VALUES ('B')")
            following = self.queue.complete(lease, "B", next_job=self.judge)
        self.assertEqual(self.queue.get(job.id).result_id, "B")
        self.assertEqual(following, self.queue.enqueue(self.judge))
        self.assertEqual(self.claim("judge").spec, self.judge)

    def test_renewal_and_expiry_fence_all_writes_even_before_reassignment(self) -> None:
        job = self.queue.enqueue(self.media)
        first = self.claim()
        self.now += 9000
        renewed = self.queue.renew(first, lease_seconds=10)
        self.assertEqual(renewed.until_ms, first.until_ms + 9000)
        self.assertEqual(self.queue.renew(renewed, lease_seconds=1), renewed)
        self.now = renewed.until_ms - 1
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))
        self.now += 1
        self.assert_stale(renewed)
        second = self.claim()
        self.assertEqual(second.number, 2)
        self.assert_stale(first)
        self.queue.complete(second, "new")
        self.assert_stale(renewed)
        self.assertEqual(self.queue.get(job.id).result_id, "new")

    def test_deadline_is_checked_after_waiting_for_write_lock(self) -> None:
        self.queue.enqueue(self.media)
        lease = self.claim()
        sync = Barrier(2, timeout=5)

        def lock_database() -> None:
            with open_database(self.path) as db, transaction(db):
                sync.wait()
                sync.wait()
                self.now = lease.until_ms

        def attempting_write(sql: str) -> None:
            if sql == "BEGIN IMMEDIATE":
                sync.wait()

        with ThreadPoolExecutor(max_workers=1) as pool:
            writer = pool.submit(lock_database)
            sync.wait()
            self.db.set_trace_callback(attempting_write)
            try:
                with self.assertRaises(LeaseLost):
                    self.queue.complete(lease, "late")
            finally:
                self.db.set_trace_callback(None)
            writer.result()
        self.assertEqual(self.claim().number, 2)

    def test_wake_after_sleep_recovers_all_interrupted_jobs_once(self) -> None:
        for i in range(6):
            self.queue.enqueue(replace(self.media, inputs={"video": str(i)}))
        interrupted = [self.claim() for _ in range(6)]
        self.now += 98_000
        for lease in interrupted:
            with self.assertRaises(LeaseLost):
                self.queue.complete(lease, "late")
        for lease in interrupted:
            new = self.claim()
            self.assertEqual((new.job_id, new.number), (lease.job_id, 2))
            self.queue.complete(new, "frames-" + new.spec.inputs["video"])
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))
        self.assertEqual(self.queue.recover_expired(), 0)
        for lease in interrupted:
            finished = self.queue.enqueue(lease.spec)
            self.assertEqual((finished.id, finished.state), (lease.job_id, "done"))

    def assert_stale(self, lease: Lease) -> None:
        before = self.queue.get(lease.job_id)
        with self.assertRaises(LeaseLost):
            self.queue.renew(lease, lease_seconds=30)
        with self.assertRaises(LeaseLost):
            self.queue.fail(lease, "старая ошибка")
        with self.assertRaises(LeaseLost):
            self.queue.pause(lease, "login_required")
        with self.assertRaises(LeaseLost):
            self.queue.complete(lease, "old", next_job=self.judge)
        self.assertEqual(self.queue.get(lease.job_id), before)
        self.assertIsNone(self.queue.pause_reason(lease.spec.stage))
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_retry_backoff_review_and_manual_requeue(self) -> None:
        job = self.queue.enqueue(self.media)
        for delay in (30_000, 60_000):
            self.queue.fail(self.claim(), "временный сбой")
            pending = self.queue.enqueue(self.media)
            self.assertEqual(pending.available_at_ms, self.now + delay)
            self.assertFalse(self.queue.requeue(job.id))
            self.now += delay - 1
            self.assertIsNone(self.queue.claim("media", lease_seconds=10))
            self.now += 1
        last = self.claim()
        self.queue.fail(last, "файл повреждён")
        self.now += 1_000_000
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))
        review = self.queue.enqueue(self.media)
        self.assertEqual(
            (review.state, review.attempts, review.reason), ("review", 3, "файл повреждён")
        )
        self.assertTrue(self.queue.requeue(job.id))
        self.assertFalse(self.queue.requeue(job.id))
        retry = self.claim()
        self.assertEqual(retry.number, 4)
        self.assertEqual(self.queue.get(job.id).attempts, 1)
        self.assert_stale(last)

    def test_three_interrupted_workers_also_require_review(self) -> None:
        job = self.queue.enqueue(self.media)
        for n in range(1, 4):
            lease = self.claim()
            self.assertEqual(lease.number, n)
            self.now = lease.until_ms
        self.assertEqual(self.queue.recover_expired(), 1)
        self.assertEqual(self.queue.recover_expired(), 0)
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))
        review = self.queue.get(job.id)
        self.assertEqual((review.state, review.attempts), ("review", 3))
        self.assertIn("срок", review.reason or "")

    def test_pause_survives_restart_without_spending_attempts_or_blocking_other_stage(self) -> None:
        job = self.queue.enqueue(self.media)
        first = self.claim()
        self.queue.pause(first, "quota_exhausted")
        with open_database(self.path) as db:
            queue = JobQueue(db, clock_ms=lambda: self.now)
            self.assertEqual(queue.pause_reason("media"), "quota_exhausted")
            for _ in range(5):
                self.assertIsNone(queue.claim("media", lease_seconds=10))
            self.assertEqual(queue.get(job.id).attempts, 0)
            queue.resume("media")
        second = self.claim()
        self.assertEqual(second.number, 2)
        self.assert_stale(first)
        other = self.queue.enqueue(replace(self.media, inputs={"video": "B"}))
        self.queue.pause(second, "login_required")
        self.queue.enqueue(self.judge)
        self.assertEqual(self.claim("judge").spec, self.judge)
        self.assertEqual(self.queue.pause_reason("media"), "login_required")
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))
        self.assertEqual(self.queue.get(other.id).attempts, 0)
        self.assertEqual(self.queue.get(job.id).attempts, 0)
        self.queue.resume("media")
        self.queue.complete(self.claim(), "B")
        self.assertEqual(self.queue.get(job.id).attempts, 1)

    def test_missing_input_and_permanent_failure_do_not_block_other_jobs(self) -> None:
        first = self.queue.enqueue(self.media)
        other = self.queue.enqueue(replace(self.media, inputs={"video": "other"}))
        self.queue.fail(self.claim(), "исходник удалён", action="needs_capture")
        self.assertEqual(self.queue.get(first.id).state, "needs_capture")
        self.queue.fail(self.claim(), "неверный формат", action="review")
        self.assertEqual(self.queue.get(other.id).state, "review")
        self.assertIsNone(self.queue.claim("media", lease_seconds=10))
        self.assertTrue(self.queue.requeue(first.id))
        self.assertEqual(self.claim().job_id, first.id)

    def test_invalid_operation_cannot_lose_a_job(self) -> None:
        job = self.queue.enqueue(self.media)
        with transaction(self.db), self.assertRaises(RuntimeError):
            self.queue.claim("media", lease_seconds=10)
        with self.assertRaises(ValueError):
            self.queue.claim("media", lease_seconds=0)
        self.assertEqual(self.queue.get(job.id), job)
        lease = self.claim()
        with self.assertRaises(ValueError):
            self.queue.renew(lease, lease_seconds=-1)
        with self.assertRaises(ValueError):
            self.queue.fail(lease, " ")
        with self.assertRaises(ValueError):
            self.queue.complete(lease, "/tmp/frames")
        with self.assertRaises(LeaseLost):
            self.queue.complete(replace(lease, spec=self.judge), "wrong-stage")
        self.queue.complete(lease, "frames")
