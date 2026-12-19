"""Ограниченный проход каждого процесса. Соединения и тяжёлые модели не делим."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from reels.adapters.codex.cli import Codex
from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import current_version, manual_batch, select_batch
from reels.adapters.sqlite.runtime import (
    calls,
    event,
    next_session,
    pressure,
    reserve,
    waiting_for_judge,
)
from reels.adapters.telegram.api import Telegram
from reels.application.collector import Capture, CollectionPaused, Limits
from reels.application.jobs import Lease
from reels.application.judge import Executor
from reels.application.media import Features, Source, TimedFile, Transcript
from reels.runtime.bot import Settings, poll
from reels.runtime.config import Config, Location
from reels.runtime.judge import run_judge
from reels.runtime.locks import process_lock
from reels.runtime.media import run_jobs
from reels.runtime.scheduler import Busy
from reels.runtime.sender import send_card


def collect_session(
    store: CollectorStore,
    session: str,
    size: int,
    offset: int,
    captures: Iterator[Capture],
    config: Config,
    running: Callable[[], bool],
) -> str:
    """После остановки дорабатываем остаток сеанса, не начинаем партию заново."""
    for position in range(offset + 1, size + 1):
        if not running():
            return "stopping"
        if store.paused():
            return "source_paused"
        if not collection_enabled(store.db):
            return "manual_pause"
        backlog = store.backlog() + waiting_for_judge(store.db)
        blocked = pressure(store.db, store.limits, config.resume_percent, backlog, store.used)
        if blocked:
            return blocked + "_limit"
        store.ready()
        capture = next(captures)
        sample = capture.sample
        if sample.position != position - offset or (
            sample.observation and sample.observation.key != (session, sample.position)
        ):
            raise ValueError("Нарушена последовательность показов")
        if sample.observation and not store.known(sample.observation.reel_code):
            size_bytes = sum(len(file.data) for file in capture.files)
            if store.used + size_bytes > store.limits.media_bytes:
                pressure(
                    store.db,
                    store.limits,
                    config.resume_percent,
                    backlog,
                    store.used,
                    required=size_bytes,
                )
                return "files_limit"
        if offset:
            obs = sample.observation
            sample = replace(
                sample,
                position=position,
                observation=replace(obs, position=position) if obs else None,
            )
            capture = replace(capture, sample=sample)
        store.save(session, capture)
    return "completed"


def _collect(
    db: sqlite3.Connection,
    location: Location,
    config: Config,
    running: Callable[[], bool],
) -> str:
    pending = next_session(db)
    if pending is None:
        return "idle"
    slot, session, size, offset = pending
    if slot[11:] not in config.collect_at:
        return "waiting_schedule"
    from reels.adapters.instagram.browser import BrowserStopped
    from reels.adapters.instagram.collector import instagram

    data = location.data
    with (
        process_lock(location.root / "collector.lock", Busy()),
        process_lock(data / "collector.active", Busy()),
    ):
        store = CollectorStore(db, data, Limits(config.queue_limit, config.media_bytes))
        source = instagram(
            location.root,
            session,
            chrome=config.chrome,
            code=None,
            extended=True,
            seconds=config.clip_seconds,
            known=store.known,
        )
        try:
            with closing(source):

                def current() -> bool:
                    pending_now = next_session(db)
                    return running() and pending_now is not None and pending_now[0] == slot

                return collect_session(store, session, size, offset, source, config, current)
        except BrowserStopped as exc:
            store.pause(str(exc))
            return "source_paused"
        except CollectionPaused:
            return "storage_or_queue_limit"


def process_media(
    queue: JobQueue,
    folder: Path,
    owner: int,
    config: Config,
    run: str,
    prepare: Callable[[Source], Features],
    speech: Callable[[TimedFile], Transcript],
) -> str:
    prepared = run_jobs(queue, folder, "media", 1, prepare=prepare)
    if prepared:
        event(queue.db, run, "media", "frames", **prepared)
    if config.manual_review:
        added = manual_batch(queue.db, owner)
        if added:
            event(queue.db, run, "media", "selection", review=added)
        return "processed" if prepared or added else "idle"
    backlog = queue.db.execute(
        "SELECT count(*) FROM jobs WHERE state IN ('pending','running')"
    ).fetchone()[0]
    backlog += waiting_for_judge(queue.db)
    # Сначала освобождаем место для заданий речи. Версию обновляем и при нулевом лимите.
    selection = select_batch(queue, owner, min(10, max(0, config.queue_limit - backlog)))
    selected = {k: selection[k] for k in ("select", "skip", "review", "invalid") if selection[k]}
    if selected:
        event(queue.db, run, "media", "selection", **selected)
    spoken = run_jobs(queue, folder, "speech", 1, speech=speech)
    if spoken:
        event(queue.db, run, "media", "speech", **spoken)
    return "processed" if prepared or selected or spoken else "idle"


def process_judge(
    queue: JobQueue,
    folder: Path,
    owner: int,
    config: Config,
    run: str,
    executor: Executor,
    running: Callable[[], bool],
) -> str:
    db = queue.db
    if pause := queue.pause_reason("judge"):
        return pause
    if calls(db, datetime.now(config.zone).date()) >= config.daily_calls:
        return "daily_limit"
    if current_version(db, owner) is None:
        return "waiting_preferences"

    def authorize(lease: Lease) -> bool:
        if not running():
            return False
        return reserve(db, datetime.now(config.zone).date(), config.daily_calls, lease)

    result = run_judge(queue, owner, folder, executor, model=config.model, reserve_call=authorize)
    if result["pause"]:
        return str(result["pause"])
    if result.get("daily_limit"):
        return "daily_limit" if running() else "stopping"
    counts = {
        k: v
        for k, v in result.items()
        if isinstance(v, int) and k not in ("cached", "no_candidates", "pending", "running")
    }
    if counts:
        event(db, run, "judge", "result", **counts)
        return "processed"
    return "idle"


def _deliver(db: sqlite3.Connection, settings: Settings, folder: Path) -> str:
    outbox = Outbox(db, settings.owner)
    outbox.recover()
    if outbox.to_review():
        return "review_required"
    if outbox.blocked_until_ms():
        return "rate_limited"
    sent = send_card(outbox, settings, None, folder)
    if not sent:
        return "idle"
    return sent.state


class Worker:
    def __init__(self, name: str, location: Location, run: str):
        self.name = name
        self.location = location
        self.run = run
        self.speech: Callable[[TimedFile], Transcript] | None = None
        self.identity: tuple[int, str] | None = None
        self.settings: Settings | None = None

    def prepare(self, source: Source) -> Features:
        from reels.adapters.media.features import prepare

        return prepare(source)

    def transcribe(self, clip: TimedFile) -> Transcript:
        if self.speech is None:
            from reels.adapters.media.speech import Speech

            self.speech = Speech()
        return self.speech(clip)

    def step(self, db: sqlite3.Connection, config: Config, running: Callable[[], bool]) -> str:
        loc = self.location
        if self.name == "collector":
            return _collect(db, loc, config, running)
        try:
            settings = loc.binding()
        except ValueError:
            return "binding_required"
        if self.settings is not None and settings != self.settings:
            return "binding_changed"
        self.settings = settings
        owner = settings.owner
        queue = JobQueue(db)
        folder = loc.data / "artifacts"
        if self.name == "media":
            with process_lock(loc.data / "media.lock", Busy()):
                return process_media(
                    queue, folder, owner, config, self.run, self.prepare, self.transcribe
                )
        if self.name == "judge":
            with process_lock(loc.root / "judge.lock", Busy()):
                return process_judge(
                    queue, folder, owner, config, self.run, Codex(loc.root), running
                )
        if self.name == "sender":
            return _deliver(db, settings, folder)
        if self.name == "bot":
            api = Telegram(settings.token)
            self.identity = self.identity or api.identity()
            poll(db, api, settings, *self.identity, loc.data, notify_source=True)
            return "listening"
        raise ValueError("Неизвестный процесс")
