"""Ограниченный проход каждого процесса. Соединения и тяжёлые модели не делим."""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path

from reels.adapters.codex.cli import Codex
from reels.adapters.sqlite.collector import CollectorStore, pause_source, source_pause_reason
from reels.adapters.sqlite.control import collection_enabled
from reels.adapters.sqlite.dialogues import next_dialogue
from reels.adapters.sqlite.feed import unchecked_feed_shows
from reels.adapters.sqlite.interests import Interests
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.misses import next_miss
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
from reels.application.collector import Capture, CollectionPaused, Limits, PreviewUnavailable
from reels.application.jobs import Lease
from reels.application.judge import MODEL, Executor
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
    *,
    feed_owner: int | None = None,
) -> str:
    """После остановки дорабатываем остаток сеанса, не начинаем партию заново."""
    for position in range(offset + 1, size + 1):
        if not running():
            return "stopping"
        if store.paused():
            return "source_paused"
        if not collection_enabled(store.db):
            return "manual_pause"
        backlog = store.backlog() + waiting_for_judge(store.db, feed_owner=feed_owner)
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


def _check_miss(
    db: sqlite3.Connection,
    location: Location,
    config: Config,
    running: Callable[[], bool],
    run: str,
) -> str:
    pending = next_miss(db, run, config.model)
    if not pending or not running() or not collection_enabled(db):
        return "idle"
    from reels.adapters.instagram.browser import BrowserStopped
    from reels.adapters.instagram.interests import dismiss_miss

    job, code = pending
    with (
        process_lock(location.root / "collector.lock", Busy()),
        process_lock(location.data / "collector.active", Busy()),
    ):
        if source_pause_reason(db):
            return "source_paused"
        # Отмечаем и отсутствие кнопки. Иначе сборщик открывал бы ссылку каждые пять секунд.
        event(db, run, "collector", "check_miss", job=job)
        owner = location.binding().owner
        interests = Interests(db, owner)
        if not interests.automatic(code, "codex"):
            return "miss_skipped"

        def claim() -> bool:
            return (
                running()
                and location.binding().owner == owner
                and interests.claim_auto(code, "codex")
            )

        try:
            outcome = dismiss_miss(location.root, config.chrome, code, claim)
        except BrowserStopped as exc:
            pause_source(db, str(exc))
            return "source_paused"
        if outcome != "skipped":
            interests.finish_auto(code, outcome)
        return "miss_" + outcome


def _collect(
    db: sqlite3.Connection,
    location: Location,
    config: Config,
    running: Callable[[], bool],
    *,
    adapt_feed: bool = False,
    auto_dialogues: bool = False,
    apply_interests: bool = False,
    reject_mismatches: bool = False,
    run: str = "",
) -> str:
    pending = next_session(db)
    if pending is None:
        if (
            run
            and adapt_feed
            and apply_interests
            and reject_mismatches
            and auto_dialogues
            and not config.manual_review
        ):
            return _check_miss(db, location, config, running, run)
        return "idle"
    slot, session, size, offset = pending
    if slot[11:] not in config.collect_at:
        return "waiting_schedule"
    from reels.adapters.instagram.browser import BrowserStopped
    from reels.adapters.instagram.collector import instagram
    from reels.runtime.collector import feed_preview

    data = location.data
    with (
        process_lock(location.root / "collector.lock", Busy()),
        process_lock(data / "collector.active", Busy()),
    ):
        store = CollectorStore(db, data, Limits(config.queue_limit, config.media_bytes))
        if store.paused():
            return "source_paused"
        if not collection_enabled(db):
            return "manual_pause"
        try:
            source = instagram(
                location.root,
                session,
                chrome=config.chrome,
                code=None,
                extended=True,
                seconds=config.clip_seconds,
                known=store.known,
                preview=None
                if config.manual_review
                else feed_preview(
                    db,
                    location,
                    adapt_feed=adapt_feed,
                    apply_interests=apply_interests,
                    reject_mismatches=reject_mismatches,
                ),
            )
            with closing(source):

                def current() -> bool:
                    pending_now = next_session(db)
                    return running() and pending_now is not None and pending_now[0] == slot

                return collect_session(
                    store,
                    session,
                    size,
                    offset,
                    source,
                    config,
                    current,
                    feed_owner=location.binding().owner if auto_dialogues else None,
                )
        except BrowserStopped as exc:
            store.pause(str(exc))
            return "source_paused"
        except PreviewUnavailable:
            return "preview_unavailable"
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
    *,
    auto_dialogues: bool = False,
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
    backlog += waiting_for_judge(queue.db, feed_owner=owner if auto_dialogues else None)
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
    *,
    auto_dialogues: bool = False,
    reject_mismatches: bool = False,
) -> str:
    db = queue.db
    limit = min(3, config.daily_calls) if auto_dialogues else config.daily_calls
    if auto_dialogues and not collection_enabled(db):
        return "manual_pause"
    if pause := queue.pause_reason("judge"):
        return pause
    if calls(db, datetime.now(config.zone).date()) >= limit:
        return "daily_limit"
    if current_version(db, owner) is None:
        return "waiting_preferences"

    feed_shows = unchecked_feed_shows(db, owner) if auto_dialogues else None
    if feed_shows is not None and not feed_shows:
        return "idle"

    reserved_job = None

    def authorize(lease: Lease) -> bool:
        nonlocal reserved_job
        if not running() or (auto_dialogues and not collection_enabled(db)):
            return False
        if not reserve(db, datetime.now(config.zone).date(), limit, lease):
            return False
        reserved_job = lease.job_id
        return True

    result = run_judge(
        queue,
        owner,
        folder,
        executor,
        model=config.model,
        reserve_call=authorize,
        feed_shows=feed_shows,
    )
    if result["pause"]:
        return str(result["pause"])
    if result.get("daily_limit"):
        return "daily_limit" if running() else "stopping"
    counts = {
        k: v
        for k, v in result.items()
        if isinstance(v, int) and k not in ("cached", "no_candidates", "pending", "running")
    }
    if auto_dialogues and reject_mismatches and reserved_job and counts.get("мимо"):
        counts["miss_job"] = reserved_job
    if counts:
        event(db, run, "judge", "result", **counts)
        return "processed"
    return "idle"


def _deliver(
    db: sqlite3.Connection,
    settings: Settings,
    folder: Path,
    *,
    auto_dialogues: bool = False,
    model: str = MODEL,
) -> str:
    outbox = Outbox(db, settings.owner)
    outbox.recover()
    if outbox.to_review():
        return "review_required"
    if outbox.blocked_until_ms():
        return "rate_limited"
    delivery_id = None
    if auto_dialogues:
        if not collection_enabled(db):
            return "manual_pause"
        delivery_id = next_dialogue(outbox, model, settings.trial)
        if delivery_id is None:
            return "idle"
    sent = send_card(outbox, settings, delivery_id, folder)
    if not sent:
        return "idle"
    return sent.state


class Worker:
    def __init__(
        self,
        name: str,
        location: Location,
        run: str,
        *,
        adapt_feed: bool = False,
        auto_dialogues: bool = False,
        apply_interests: bool = False,
        reject_mismatches: bool = False,
    ):
        self.reject_mismatches = reject_mismatches and apply_interests and adapt_feed
        self.apply_interests = apply_interests
        self.auto_dialogues = auto_dialogues
        self.adapt_feed = adapt_feed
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
            return _collect(
                db,
                loc,
                config,
                running,
                adapt_feed=self.adapt_feed,
                auto_dialogues=self.auto_dialogues,
                apply_interests=self.apply_interests,
                reject_mismatches=self.reject_mismatches,
                run=self.run,
            )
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
                    queue,
                    folder,
                    owner,
                    config,
                    self.run,
                    self.prepare,
                    self.transcribe,
                    auto_dialogues=self.auto_dialogues,
                )
        if self.name == "judge":
            with process_lock(loc.root / "judge.lock", Busy()):
                return process_judge(
                    queue,
                    folder,
                    owner,
                    config,
                    self.run,
                    Codex(loc.root),
                    running,
                    auto_dialogues=self.auto_dialogues,
                    reject_mismatches=self.reject_mismatches,
                )
        if self.name == "sender":
            return _deliver(
                db, settings, folder, auto_dialogues=self.auto_dialogues, model=config.model
            )
        if self.name == "bot":
            api = Telegram(settings.token)
            self.identity = self.identity or api.identity()
            poll(db, api, settings, *self.identity, loc.data, notify_source=True)
            return "listening"
        raise ValueError("Неизвестный процесс")
