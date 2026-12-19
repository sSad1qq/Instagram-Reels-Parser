"""Два отдельных процесса с разными подключениями к одной базе."""

import sys
import unittest
from multiprocessing import get_context
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier

from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.synthetic import synthetic_observation
from reels.application.jobs import JobSpec, Lease, LeaseLost
from reels.application.probe import Sample

if sys.platform == "win32":
    from multiprocessing.connection import PipeConnection as Connection
else:
    from multiprocessing.connection import Connection


def _worker(path: Path, start: Barrier, pipe: Connection) -> None:
    now = 0
    with pipe, open_database(path) as db:
        queue = JobQueue(db, clock_ms=lambda: now)
        start.wait()
        lease = queue.claim("media", lease_seconds=60)
        pipe.send(lease)
        # Родитель управляет порядком возобновления процессов и временем проверки.
        now = pipe.recv()
        if lease is None:
            recovered = queue.claim("media", lease_seconds=60)
            assert recovered is not None
            queue.complete(
                recovered, "new", next_job=JobSpec("judge", recovered.spec.reel_code, {"id": "new"})
            )
        else:
            try:
                queue.complete(
                    lease, "late", next_job=JobSpec("judge", lease.spec.reel_code, {"id": "late"})
                )
            except LeaseLost:
                return
            raise AssertionError("Принят результат просроченного исполнителя")


class JobProcessTests(unittest.TestCase):
    def test_suspended_worker_cannot_overwrite_recovered_result(self) -> None:
        self._race(terminate=False)

    def test_second_worker_finishes_after_first_is_terminated(self) -> None:
        self._race(terminate=True)

    def _race(self, *, terminate: bool) -> None:
        path = Path(self.enterContext(TemporaryDirectory())) / "jobs.sqlite3"
        feed = synthetic_observation()
        with open_database(path) as db:
            queue = JobQueue(db, clock_ms=lambda: 0)
            queue.save_and_enqueue(
                feed.session_id, Sample(1, feed, None), stage="media", inputs={"id": "video"}
            )

        context = get_context("spawn")
        start = context.Barrier(2, timeout=15)
        pipes: list[Connection] = []
        workers = []
        try:
            for _ in range(2):
                parent, child = context.Pipe()
                pipes.append(parent)
                process = context.Process(target=_worker, args=(path, start, child))
                process.start()
                child.close()
                workers.append(process)
            for pipe in pipes:
                self.assertTrue(pipe.poll(20), "Нет ответа от исполнителя")
            claims = [pipe.recv() for pipe in pipes]
            self.assertEqual(claims.count(None), 1)
            second = claims.index(None)
            first = 1 - second
            lease = claims[first]
            self.assertIsInstance(lease, Lease)
            self.assertEqual(lease.number, 1)
            if terminate:
                workers[first].terminate()
                workers[first].join(10)
                self.assertFalse(workers[first].is_alive())
                self.assertNotEqual(workers[first].exitcode, 0)
            pipes[second].send(lease.until_ms)
            workers[second].join(10)
            self.assertEqual(workers[second].exitcode, 0)
            if not terminate:
                pipes[first].send(lease.until_ms)
                workers[first].join(10)
                self.assertEqual(workers[first].exitcode, 0)
        finally:
            for worker in workers:
                if worker.is_alive():
                    worker.kill()
                worker.join(5)
                worker.close()
            for pipe in pipes:
                pipe.close()

        with open_database(path) as db:
            queue = JobQueue(db)
            job = queue.get(lease.job_id)
            self.assertEqual((job.state, job.attempts, job.result_id), ("done", 2, "new"))
            following = queue.claim("judge", lease_seconds=30)
            assert following is not None
            self.assertEqual(following.spec.inputs, {"id": "new"})
            self.assertIsNone(queue.claim("judge", lease_seconds=30))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
