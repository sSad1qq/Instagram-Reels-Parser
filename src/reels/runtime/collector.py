"""Явный запуск ограниченной партии. Получение следующей карточки только при наличии места."""

import fcntl
import json
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from uuid import uuid4

from reels.adapters.instagram.browser import BrowserStopped
from reels.adapters.instagram.collector import instagram
from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.database import open_database
from reels.application.collector import CLIP_SECONDS, Capture, CollectionPaused, Limits
from reels.application.probe import TARGET, Sample, summary
from reels.runtime.paths import trial_directory


@contextmanager
def _exclusive(root: Path) -> Iterator[None]:
    # Одна блокировка для всех запусков с этим профилем, включая тестовые партии.
    with (root / "collector.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CollectionPaused("Сборщик уже запущен") from None
        yield


def _consume(
    store: CollectorStore, session: str, source: Iterator[Capture], count: int, resume: bool
) -> None:
    samples: list[Sample] = []
    events: Counter[str] = Counter()
    created = files = clips = 0
    status = "прервано"
    try:
        for index in range(1, count + 1):
            store.ready(resume=resume and index == 1)
            capture = next(source)
            sample = capture.sample
            if sample.position != index:
                raise ValueError("Нарушена последовательность показов")
            event, added = store.save(session, capture, resume=resume and index == 1)
            samples.append(sample)
            events[event] += 1
            if added:
                created += 1
                files += added
                clips += int(capture.has_audio is not None)
            label = sample.reason or ("новое задание" if added else "повторный замер")
            print(f"{index}/{count} — {label}", flush=True)
            if resume and index == 1 and not sample.observation and store.paused():
                raise CollectionPaused("Контрольный показ не подтверждён. Источник на паузе")
        status = "завершено"
    except BrowserStopped as exc:
        status = str(exc)
        store.pause(status)
        raise
    except CollectionPaused as exc:
        status = str(exc)
        raise
    finally:
        result = summary(samples, {}, None)
        # Диагностическую сверку probe нельзя подменять автоматическим сбором.
        for key in ("unreviewed", "correct", "wrong", "matching_passed", "restart_ok"):
            result.pop(key)
        result.update(
            mode="collect",
            session=session,
            status=status,
            events=dict(events),
            jobs_created=created,
            files_created=files,
            video_files=clips,
            queue=store.backlog(),
            media_bytes=store.used,
        )
        print(json.dumps(result, ensure_ascii=False), flush=True)


def collect(
    root: Path,
    count: int,
    *,
    chrome: bool = False,
    code: str | None = None,
    extended: bool = True,
    seconds: int = CLIP_SECONDS,
    limits: Limits | None = None,
    trial: str | None = None,
    resume: bool = False,
) -> None:
    if not 1 <= count <= TARGET or (code is not None and count != 1):
        raise ValueError("Для ссылки нужен один показ, для ленты — от 1 до 50")
    if not 2 <= seconds <= 90:
        raise ValueError("Укажите от 2 до 90 секунд записи")
    session = uuid4().hex
    with _exclusive(root):
        data = trial_directory(root, trial)
        with open_database(data / "reels.sqlite3") as db:
            store = CollectorStore(db, data, limits or Limits())
            source = instagram(
                root,
                session,
                chrome=chrome,
                code=code,
                extended=extended,
                seconds=seconds,
                known=store.known,
            )
            with closing(source):
                _consume(store, session, source, count, resume)
