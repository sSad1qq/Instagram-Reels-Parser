"""Лента и отдельная ссылка используют одну проверку активной публикации."""

from base64 import b64decode
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack
from dataclasses import replace
from importlib.resources import files
from pathlib import Path

from playwright.sync_api import BrowserContext, JSHandle, Page

from reels.adapters.instagram.browser import FEED, chromium, open_page
from reels.adapters.instagram.details import collect_details
from reels.adapters.instagram.feed import Snapshot, capture_frames, next_card, read, wait_card
from reels.adapters.instagram.fields import reel_code
from reels.application.collector import MAX_CLIP_BYTES, Capture, MediaFile
from reels.application.probe import Sample, rejection

_RECORD = files(__package__).joinpath("record.js").read_text(encoding="utf-8")

_RETRYABLE = {"empty", "timeout", "encoder", "setup", "draw", "read", "no_video", "not_ready"}
_TERMINAL = {"unsupported", "short", "denied", "too_large", "audio_unavailable"}


def record(page: Page, session: str, position: int, snap: Snapshot, seconds: int) -> Capture:
    issues: list[str] = []
    previous: JSHandle | None = None
    with ExitStack() as stack:
        while True:
            handle = page.evaluate_handle(
                _RECORD,
                {
                    "element": snap.card.element,
                    "seconds": seconds,
                    "maxBytes": MAX_CLIP_BYTES,
                    "previous": previous,
                },
            )
            stack.callback(handle.dispose)
            state = handle.evaluate("r => ({span: r.span, changed: r.changed})")
            if state.get("changed"):
                return Capture(Sample(position, None, "смена плеера перед записью"))
            keep = False
            try:
                sample, frames = capture_frames(
                    page, session, position, snap, span=state.get("span", 0)
                )
                keep = bool(sample.observation)
            finally:
                result = handle.evaluate(
                    "(r, keep) => r.finish ? r.finish(keep) : {issue: r.issue}", keep
                )
            if not keep:
                return Capture(sample)
            if result.get("changed"):
                return Capture(Sample(position, None, "смена плеера во время записи"))

            issue = result.get("issue")
            if issue:
                issues.append(issue if issue in _RETRYABLE or issue in _TERMINAL else "unknown")
            if result.get("data"):
                clip = MediaFile(
                    0, round(result["start"] * 1000), b64decode(result["data"], validate=True)
                )
                return Capture(sample, (clip, *frames), result["hasAudio"], tuple(issues))
            if previous is not None or issue not in _RETRYABLE:
                return Capture(sample, tuple(frames), recording_issues=tuple(issues))

            # Повторяем весь захват один раз. Кадры и время первой попытки
            # нельзя соединять со второй записью, даже если код не изменился.
            current = read(page)
            if isinstance(current, str) or current.card != snap.card:
                return Capture(Sample(position, None, "смена карточки перед повтором записи"))
            snap = current
            previous = handle


def from_browser(
    context: BrowserContext,
    session: str,
    *,
    code: str | None,
    extended: bool,
    seconds: int,
    known: Callable[[str], bool] | None = None,
) -> Iterator[Capture]:
    # Открываем только известный домен, без параметров присланной ссылки.
    page = open_page(context, FEED if code is None else f"{FEED}{code}/")
    snap = wait_card(page)
    extra = None
    position = 1
    while True:
        if code is not None and snap.card.code != code:
            yield Capture(Sample(position, None, "открылась другая публикация"))
            return
        if reason := rejection(snap.card, snap.card):
            captured = Capture(Sample(position, None, reason))
        elif known and snap.card.code and known(snap.card.code):
            # Для нового замера достаточно короткой сверки. Видео уже есть в реестре.
            sample, frames = capture_frames(page, session, position, snap)
            captured = Capture(sample, tuple(frames) if sample.observation else ())
        else:
            captured = record(page, session, position, snap, seconds)
        sample = captured.sample
        if obs := sample.observation:
            if reel_code(obs.source_url) != obs.reel_code or (code and obs.reel_code != code):
                captured = Capture(Sample(position, None, "ссылка на другую публикацию"))
            elif extended:
                extra = extra or context.new_page()
                extra.bring_to_front()
                details, _ = collect_details(extra, sample)
                captured = replace(captured, sample=replace(sample, details=details))
        yield captured
        if code is not None:
            return
        if extra:
            page.bring_to_front()
        snap = next_card(page, snap.card)
        position += 1


def instagram(
    root: Path,
    session: str,
    *,
    chrome: bool,
    code: str | None,
    extended: bool,
    seconds: int,
    known: Callable[[str], bool],
) -> Generator[Capture]:
    with chromium(root / ("chrome" if chrome else "chromium"), chrome=chrome) as context:
        yield from from_browser(
            context, session, code=code, extended=extended, seconds=seconds, known=known
        )
