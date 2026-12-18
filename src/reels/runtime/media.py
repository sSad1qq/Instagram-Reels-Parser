"""Одна партия на Mac. Сетевой доступ нужен только явной команде загрузки модели."""

from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, wait
from pathlib import Path
from typing import Literal

from reels.adapters.sqlite.cleanup import cleanup
from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.media import (
    load_source,
    media_status,
    request_speech,
    save_features,
    save_transcript,
    timeline,
)
from reels.application.jobs import Lease, LeaseLost
from reels.application.media import (
    Features,
    InvalidCapture,
    ModelUnavailable,
    RecognitionError,
    Source,
    TimedFile,
    Transcript,
)
from reels.runtime.locks import process_lock
from reels.runtime.paths import data_root, trial_directory

_LEASE_SECONDS = 60


def _compute[T](
    queue: JobQueue, lease: Lease, pool: ThreadPoolExecutor, work: Callable[[], T]
) -> T:
    # Только вычисление уходит в поток. Соединение SQLite остаётся в главном потоке.
    future = pool.submit(work)
    while not wait([future], timeout=_LEASE_SECONDS / 3).done:
        queue.renew(lease, lease_seconds=_LEASE_SECONDS)
    return future.result()


def _process(
    queue: JobQueue,
    folder: Path,
    lease: Lease,
    pool: ThreadPoolExecutor,
    prepare: Callable[[Source], Features] | None,
    speech: Callable[[TimedFile], Transcript] | None,
) -> str:
    try:
        source = load_source(queue.db, folder, lease)
        if lease.spec.stage == "media":
            assert prepare is not None
            features = _compute(queue, lease, pool, lambda: prepare(source))
            save_features(queue, lease, features)
            return "prepared"
        assert speech is not None
        clip = source.clip
        result = (
            _compute(queue, lease, pool, lambda: speech(clip))
            if clip is not None
            else Transcript("unavailable")
        )
        save_transcript(queue, lease, result)
        return result.status
    except (ModelUnavailable, ImportError):
        queue.release(lease)
        raise
    except InvalidCapture:
        queue.fail(lease, "Нужна повторная запись исходных файлов", action="needs_capture")
        return "needs_capture"
    except RecognitionError:
        queue.fail(lease, "Ошибка распознавания речи")
        return "error"


def run_jobs(
    queue: JobQueue,
    folder: Path,
    stage: Literal["media", "speech"],
    limit: int,
    *,
    prepare: Callable[[Source], Features] | None = None,
    speech: Callable[[TimedFile], Transcript] | None = None,
    show: int | None = None,
) -> dict[str, int]:
    target = request_speech(queue, show) if show is not None else None
    if target and target.state == "done":
        return {"cached": 1}
    counts: Counter[str] = Counter()
    with ThreadPoolExecutor(max_workers=1) as pool:
        for _ in range(1 if target else limit):
            lease = queue.claim(
                stage, lease_seconds=_LEASE_SECONDS, job_id=target.id if target else None
            )
            if lease is None:
                if target:
                    counts[queue.get(target.id).state] += 1
                break
            try:
                counts[_process(queue, folder, lease, pool, prepare, speech)] += 1
            except LeaseLost:
                counts["expired"] += 1
                break
    return dict(counts)


def media(
    action: str,
    *,
    trial: str | None,
    limit: int,
    show: int | None,
    apply: bool,
) -> dict[str, object]:
    result: dict[str, object] = {"mode": "media-" + action}
    if action == "download":
        from reels.adapters.media.speech import model_path

        model_path(download=True)
        return {**result, "model": "small"}
    data = trial_directory(data_root(), trial, create=False)
    path = data / "reels.sqlite3"
    folder = data / "artifacts"
    if not path.is_file():
        raise ValueError("Нет базы с собранными роликами. Проверьте имя теста")
    if action in ("status", "inspect") or (action == "cleanup" and not apply):
        with read_database(path) as db:
            if action == "inspect":
                assert show is not None
                return {**result, **timeline(db, show)}
            if action == "status":
                return {**result, "items": media_status(db, limit)}
            return {**result, **cleanup(JobQueue(db), folder, limit, apply=False)}
    # Проверяем дополнительные зависимости до обновления старой базы.
    if action == "prepare":
        from reels.adapters.media.features import prepare
    elif action == "speech":
        from reels.adapters.media.speech import Speech

    with process_lock(data / "media.lock"), open_database(path) as db:
        queue = JobQueue(db)
        if action == "cleanup":
            with process_lock(data / "collector.active"):
                result.update(cleanup(queue, folder, limit, apply=True))
        elif action == "prepare":
            result.update(run_jobs(queue, folder, "media", limit, prepare=prepare))
        elif action == "speech":
            result.update(run_jobs(queue, folder, "speech", limit, speech=Speech(), show=show))
        else:
            raise ValueError("Неизвестная команда обработки медиа")
    return result
