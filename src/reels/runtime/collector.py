"""Явный запуск ограниченной партии. Получение следующей карточки только при наличии места."""

import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path
from time import sleep
from uuid import uuid4

from reels.adapters.instagram.browser import BrowserStopped
from reels.adapters.instagram.collector import instagram
from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.interests import Interests
from reels.adapters.sqlite.preferences import english_examples, load_policy
from reels.application.collector import (
    CLIP_SECONDS,
    AdaptivePreview,
    Capture,
    CollectionPaused,
    Limits,
    ManualPause,
    OwnerVote,
    Preview,
    PreviewUnavailable,
)
from reels.application.probe import TARGET, Sample, summary
from reels.domain.preferences import ENGLISH_RULES
from reels.runtime.config import Location
from reels.runtime.locks import process_lock
from reels.runtime.paths import trial_directory


def feed_preview(
    db: sqlite3.Connection,
    location: Location,
    *,
    adapt_feed: bool = False,
    apply_interests: bool = False,
    reject_mismatches: bool = False,
) -> Preview | AdaptivePreview | None:
    # Без настроенного отбора сборщик по-прежнему работает без Telegram и media.
    if (
        not adapt_feed
        and not db.execute(
            """SELECT 1 FROM preference_versions v WHERE rules IN (?, ?)
           AND id = (SELECT max(id) FROM preference_versions
                     WHERE recipient_id = v.recipient_id)""",
            tuple(ENGLISH_RULES.values()),
        ).fetchone()
    ):
        return None
    owner = location.binding().owner
    policy = load_policy(db, owner) if adapt_feed else None
    examples = policy.examples if policy else english_examples(db, owner)
    if examples is None:
        return None
    try:
        from reels.adapters.media.preview import EnglishPreview
    except ImportError as exc:
        raise PreviewUnavailable("Для проверки английской речи нужны зависимости media") from exc
    preview = EnglishPreview(examples)
    if not policy:
        return preview
    interests = Interests(db, owner)

    def vote(code: str) -> OwnerVote | None:
        item = interests.vote(code)
        if not item:
            return None
        if not apply_interests or interests.choice(code) != item:
            return OwnerVote(item.positive)
        return OwnerVote(
            item.positive,
            lambda: interests.claim(item),
            lambda status: interests.finish(item, status),
        )

    def dismiss(code: str, reason: str) -> OwnerVote | None:
        if reason not in ("ai", "language") or not interests.automatic(code, reason):
            return None
        return OwnerVote(
            False,
            lambda: interests.claim_auto(code, reason),
            lambda status: interests.finish_auto(code, status),
        )

    return AdaptivePreview(
        policy,
        preview.vector,
        preview,
        vote,
        dismiss if apply_interests and reject_mismatches else None,
    )


@contextmanager
def _exclusive(root: Path) -> Iterator[None]:
    # Одна блокировка для всех запусков с этим профилем, включая тестовые партии.
    with process_lock(root / "collector.lock", CollectionPaused("Сборщик уже запущен")):
        yield


def _wait_ready(store: CollectorStore, resume: bool) -> None:
    waiting = False
    while True:
        try:
            store.ready(resume=resume)
            return
        except ManualPause as exc:
            if not waiting:
                print(exc, flush=True)
                waiting = True
            sleep(0.5)


def _consume(
    store: CollectorStore, session: str, source: Iterator[Capture], count: int, resume: bool
) -> None:
    samples: list[Sample] = []
    events: Counter[str] = Counter()
    video_issues: Counter[str] = Counter()
    created = files = clips = recovered = 0
    status = "прервано"
    try:
        for index in range(1, count + 1):
            _wait_ready(store, resume and index == 1)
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
                video_issues.update(capture.recording_issues)
                if capture.has_audio is not None and capture.recording_issues:
                    recovered += 1
            label = sample.reason or ("новое задание" if added else "повторный замер")
            if capture.feed:
                label += f" ({capture.feed.action}, {capture.feed.elapsed_ms} мс)"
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
            video_recovered=recovered,
            video_issues=dict(video_issues),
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
    adapt_feed: bool = False,
    apply_interests: bool = False,
    reject_mismatches: bool = False,
) -> None:
    if reject_mismatches and not apply_interests:
        raise ValueError("Для --reject-mismatches требуется --apply-interests")
    if apply_interests and not adapt_feed:
        raise ValueError("Для --apply-interests требуется --adapt-feed")
    if adapt_feed and code is not None:
        raise ValueError("--adapt-feed применяется только к ленте, без --link")
    if not 1 <= count <= TARGET or (code is not None and count != 1):
        raise ValueError("Для ссылки нужен один показ, для ленты — от 1 до 50")
    if not 2 <= seconds <= 90:
        raise ValueError("Укажите от 2 до 90 секунд записи")
    session = uuid4().hex
    with _exclusive(root):
        data = trial_directory(root, trial)
        with process_lock(data / "collector.active"), open_database(data / "reels.sqlite3") as db:
            store = CollectorStore(db, data, limits or Limits())
            source = instagram(
                root,
                session,
                chrome=chrome,
                code=code,
                extended=extended,
                seconds=seconds,
                known=store.known,
                preview=feed_preview(
                    db,
                    Location(root, trial),
                    adapt_feed=adapt_feed,
                    apply_interests=apply_interests,
                    reject_mismatches=reject_mismatches,
                )
                if code is None
                else None,
            )
            with closing(source):
                _consume(store, session, source, count, resume)
