"""Явный запуск оценки на Mac. В каждый момент выполняется один внешний запрос."""

import json
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from time import monotonic_ns

from reels.adapters.codex.cli import Codex
from reels.adapters.codex.contract import validate
from reels.adapters.sqlite.database import open_database, read_database, transaction
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.judge import (
    Stale,
    has_saved_verdict,
    inspect_verdict,
    judge_status,
    load_candidate,
    read_images,
    record_call,
    request_judgment,
    save_verdict,
    targets,
)
from reels.application.collector import Artifact
from reels.application.jobs import Lease, LeaseLost
from reels.application.judge import (
    MODEL,
    Candidate,
    ExecutionError,
    Executor,
    InvalidAnswer,
    Paused,
    check_model,
)
from reels.application.media import InvalidCapture, Transcript, plausible_english
from reels.runtime.bot import Settings
from reels.runtime.locks import process_lock
from reels.runtime.paths import data_root, trial_directory

# Вход ограничен 15 с, вызов — 120 с. После сна Mac поздний ответ отсечёт очередь.
_LEASE = 180


def _process(
    queue: JobQueue,
    owner: int,
    folder: Path,
    lease: Lease,
    show: int,
    candidate: Candidate,
    executor: Executor,
    revision: int,
    reserve_call: Callable[[Lease], bool] | None,
) -> str:
    start = None

    def elapsed() -> int:
        assert start is not None
        return (monotonic_ns() - start) // 1_000_000

    try:
        images = read_images(queue.db, folder, lease.spec, candidate)
        executor.check_login()
        if queue.db.execute("PRAGMA data_version").fetchone()[0] != revision:
            inputs = lease.spec.inputs
            spec, _ = load_candidate(
                queue.db, owner, int(inputs["preferences"]), show, inputs["model"]
            )
            if spec != lease.spec:
                raise Stale
        queue.renew(lease, lease_seconds=_LEASE)
        if reserve_call is not None and not reserve_call(lease):
            queue.release(lease)
            return "daily_limit"
        start = monotonic_ns()
        raw = executor.evaluate(candidate, images, lease.spec.inputs["model"])
        verdict = validate(raw, candidate)
        save_verdict(queue, lease, owner, show, verdict, elapsed())
        return verdict.decision
    except InvalidCapture:
        queue.fail(lease, "Нужны исходные кадры", action="needs_capture")
        return "needs_capture"
    except Paused as exc:
        with transaction(queue.db):
            queue.pause(lease, exc.reason)
            if start is not None:
                record_call(queue, lease, exc.reason, elapsed())
        return "paused"
    except Stale:
        with transaction(queue.db):
            queue.release(lease)
            if start is not None:
                record_call(queue, lease, "stale", elapsed())
        return "stale"
    except (InvalidAnswer, ExecutionError, OSError, ValueError) as exc:
        if isinstance(exc, ValueError) and start is None:
            queue.release(lease)
            raise
        invalid = isinstance(exc, InvalidAnswer)
        status = "invalid" if invalid else "error"
        with transaction(queue.db):
            queue.fail(lease, "Ответ не прошёл проверку" if invalid else "Сбой оценки Codex")
            if start is not None:
                record_call(queue, lease, status, elapsed())
        return status


def run_judge(
    queue: JobQueue,
    owner: int,
    folder: Path,
    executor: Executor,
    *,
    limit: int = 1,
    show: int | None = None,
    resume: bool = False,
    retry: bool = False,
    model: str = MODEL,
    reserve_call: Callable[[Lease], bool] | None = None,
    feed_shows: set[int] | None = None,
) -> dict[str, object]:
    check_model(model)
    if retry and show is None:
        raise ValueError("Для повтора укажите --show")
    pause = queue.pause_reason("judge")
    if pause and not resume:
        return {"pause": pause}
    if resume and not pause:
        raise ValueError("Оценка не на паузе. Уберите --resume")
    counts: Counter[str] = Counter()
    processed = 0
    for version, number in targets(queue, owner, show):
        if feed_shows is not None and number not in feed_shows:
            continue
        revision = queue.db.execute("PRAGMA data_version").fetchone()[0]
        try:
            spec, candidate = load_candidate(queue.db, owner, version, number, model)
        except Stale:
            counts["stale"] += 1
            break
        except ValueError:
            counts["damaged"] += 1
            continue
        if feed_shows is not None and not candidate.english_only:
            continue
        job = request_judgment(queue, spec)
        if job.state == "done":
            counts["cached"] += 1
            continue
        if retry:
            queue.requeue(job.id)
        lease = queue.claim("judge", job_id=job.id, lease_seconds=_LEASE, probe=resume)
        if lease is None:
            counts[queue.get(job.id).state] += 1
            continue
        try:
            if candidate.english_only and not plausible_english(
                " ".join(part.text for part in candidate.speech.segments)
            ):
                queue.complete(lease, "insufficient_speech")
                counts["insufficient_speech"] += 1
                continue
            status = _process(
                queue, owner, folder, lease, number, candidate, executor, revision, reserve_call
            )
        except LeaseLost:
            counts["expired"] += 1
            break
        processed += 1
        counts[status] += 1
        if resume or status in ("paused", "stale", "daily_limit") or processed >= limit:
            break
    if not counts:
        cached = show is not None and has_saved_verdict(queue.db, owner, show, model)
        counts["cached" if cached else "no_candidates"] = 1
    return {"pause": queue.pause_reason("judge"), **counts}


def _demo() -> dict[str, object]:
    candidate = Candidate(
        "Demo11", (Artifact(1, 200, 1, "0" * 64),), Transcript("unavailable"), None, [], []
    )
    response = {
        "reel_code": "Demo11",
        "decision": "на проверку",
        "reason": "Слышна ли речь, неизвестно.",
        "frames": [{"number": 1, "time_ms": 200}],
        "quotes": [],
        "missing": ["Звук"],
    }
    verdict = validate(json.dumps(response).encode(), candidate)
    rejected = 0
    for change in ({"reel_code": "Other"}, {"frames": [{"number": 2, "time_ms": 200}]}):
        try:
            validate(json.dumps({**response, **change}).encode(), candidate)
        except InvalidAnswer:
            rejected += 1
    return {"mode": "judge-demo", "decision": verdict.decision, "rejected": rejected}


def judge(
    action: str,
    *,
    trial: str | None = None,
    limit: int = 1,
    show: int | None = None,
    resume: bool = False,
    retry: bool = False,
    model: str = MODEL,
    use_codex: bool = False,
) -> dict[str, object]:
    if action == "demo":
        return _demo()
    root = data_root()
    settings = Settings.load(root / "telegram.json")
    if settings.trial != trial:
        raise ValueError("Режим --trial должен совпадать с привязкой бота")
    data = trial_directory(root, trial, create=False)
    path = data / "reels.sqlite3"
    if not path.is_file():
        raise ValueError("Не найдена база привязанного чата")
    if action in ("status", "inspect"):
        with read_database(path) as db:
            db.execute("BEGIN")
            if action == "inspect":
                assert show is not None
                return {"mode": "judge-inspect", **inspect_verdict(db, settings.owner, show)}
            return {"mode": "judge-status", **judge_status(db, settings.owner, limit)}
    if action != "run" or not use_codex:
        raise ValueError("Для вызова Codex нужна команда judge run --use-codex")
    with process_lock(root / "judge.lock"), open_database(path) as db:
        result = run_judge(
            JobQueue(db),
            settings.owner,
            data / "artifacts",
            Codex(root),
            limit=limit,
            show=show,
            resume=resume,
            retry=retry,
            model=model,
        )
        return {"mode": "judge-run", "model": model, **result}
