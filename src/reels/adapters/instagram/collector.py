"""Лента и отдельная ссылка используют одну проверку активной публикации."""

import re
from base64 import b64decode
from collections.abc import Callable, Generator, Iterator
from contextlib import ExitStack
from dataclasses import replace
from importlib.resources import files
from math import isfinite
from pathlib import Path
from time import monotonic

from playwright.sync_api import BrowserContext, JSHandle, Page

from reels.adapters.instagram.browser import FEED, chromium, open_page
from reels.adapters.instagram.details import collect_details
from reels.adapters.instagram.feed import Snapshot, capture_frames, next_card, read, wait_card
from reels.adapters.instagram.fields import reel_code
from reels.adapters.instagram.interests import apply_interest
from reels.adapters.instagram.playback import watch_tail
from reels.application.collector import (
    MAX_CLIP_BYTES,
    AdaptivePreview,
    Capture,
    MediaFile,
    OwnerVote,
    Preview,
)
from reels.application.probe import Sample, rejection
from reels.domain.feed import TAIL_LIMIT, Action, FeedResult, Tail, clip_limit

_RECORD = files(__package__).joinpath("record.js").read_text(encoding="utf-8")

_RETRYABLE = {"empty", "timeout", "encoder", "setup", "draw", "read", "no_video", "not_ready"}
_TERMINAL = {"unsupported", "short", "denied", "too_large", "audio_unavailable"}
_FOREIGN = "другой язык подтверждён двумя пробами"


def _label_reason(snap: Snapshot) -> str | None:
    label = snap.card.ai_label
    if label in ("AI-generated profile", "AI content"):
        return f"метка Instagram {label}"
    return None


def screen(page: Page, snap: Snapshot, preview: Preview) -> str | None:
    """Проба не создаёт захвата. Длинная запись начнётся заново с проверкой плеера."""
    if reason := _label_reason(snap):
        return reason
    image = page.screenshot(
        clip=snap.data["clip"], type="jpeg", quality=78, scale="css", timeout=5_000
    )
    if not preview.scene(image):
        return "сцена не похожа на примеры"
    return _speech(page, snap, preview)


def _same_player(current: Snapshot | str, snap: Snapshot) -> bool:
    return (
        not isinstance(current, str)
        and current.card == snap.card
        and current.data.get("sourceId") == snap.data.get("sourceId")
    )


def _speech(
    page: Page, snap: Snapshot, preview: Preview, *, brief: bool = False, confirm: bool = False
) -> str | None:
    foreign = getattr(preview, "foreign_language", None) if confirm else None
    first: str | None = None
    after: float | None = None
    for seconds in (3, 6):
        current = read(page)
        if not _same_player(current, snap):
            return "смена карточки при проверке речи"
        handle = page.evaluate_handle(
            _RECORD,
            {
                "element": snap.card.element,
                "seconds": seconds,
                "maxBytes": MAX_CLIP_BYTES,
                "previous": None,
                "after": after,
            },
        )
        try:
            span = handle.evaluate("r => r.span")
            if not span:
                return "не удалось проверить речь"
            page.wait_for_timeout(span * 1000)
            result = handle.evaluate("r => r.finish(true)")
        finally:
            handle.dispose()
        current = read(page)
        if result.get("changed") or not _same_player(current, snap):
            return "смена карточки при проверке речи"
        if not result.get("data") or not result.get("hasAudio"):
            return "нет звука для проверки речи"
        try:
            clip = b64decode(result["data"], validate=True)
        except (TypeError, ValueError):
            return "не удалось проверить речь"
        language = preview.speech(clip)
        if first is not None and language != "other":
            break
        if language == "english":
            current = read(page)
            if not _same_player(current, snap):
                return "смена карточки при проверке речи"
            return None
        if language == "other":
            # Вторая проба после неопределённой первой не даёт двух подтверждений.
            if not callable(foreign) or (seconds == 6 and first is None):
                break
            start, end = result.get("start"), result.get("end")
            if (
                not snap.data.get("sourceId")
                or result.get("issue")
                or type(start) not in (int, float)
                or type(end) not in (int, float)
                or not isfinite(end)
                or not 0 <= start <= end - 0.8
                or (after is not None and start < after)
            ):
                break
            detected = foreign(clip)
            if (
                not isinstance(detected, str)
                or not re.fullmatch("[a-z]{2,3}", detected)
                or detected in {"en", "und", "xx"}
            ):
                break
            if first is not None:
                if detected == first and _same_player(read(page), snap):
                    return _FOREIGN
                break
            first, after = detected, end
        elif brief or span < seconds:
            break
    return "английская речь не подтверждена"


def record(page: Page, session: str, position: int, snap: Snapshot, seconds: int) -> Capture:
    if reason := _label_reason(snap):
        return Capture(Sample(position, None, reason))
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
            if not _same_player(current, snap):
                return Capture(Sample(position, None, "смена карточки перед повтором записи"))
            assert isinstance(current, Snapshot)
            snap = current
            previous = handle


def _adaptive_capture(
    page: Page,
    session: str,
    position: int,
    snap: Snapshot,
    seconds: int,
    adaptive: AdaptivePreview,
) -> tuple[Capture, Action]:
    image = page.screenshot(
        clip=snap.data["clip"], type="jpeg", quality=78, scale="css", timeout=5_000
    )
    if not _same_player(read(page), snap):
        return Capture(Sample(position, None, "смена карточки при проверке сцены")), "ignored"
    action = adaptive.policy.choose(adaptive.vector(image))
    if action == "skip":
        return Capture(Sample(position, None, "сцена не похожа на примеры")), action
    reason = _speech(
        page,
        snap,
        adaptive.preview,
        brief=action == "explore",
        confirm=adaptive.dismiss is not None,
    )
    if reason:
        return Capture(Sample(position, None, reason)), action
    return record(page, session, position, snap, clip_limit(action, seconds)), action


def _apply_vote(page: Page, snap: Snapshot, vote: OwnerVote) -> None:
    if vote.claim and vote.finish:
        outcome = apply_interest(page, snap, positive=vote.positive, claim=vote.claim)
        if outcome != "skipped":
            vote.finish(outcome)


def _dismiss(page: Page, snap: Snapshot, adaptive: AdaptivePreview, sample: Sample) -> None:
    # Сходство сцены, отсутствие звука или слабая уверенность не означают отказ.
    code = snap.card.code
    if not adaptive.dismiss or not code or len(code) > 128 or reel_code(snap.card.url) != code:
        return
    if _label_reason(snap):
        reason = "ai"
    elif sample.reason == _FOREIGN:
        reason = "language"
    else:
        return
    if not snap.data.get("ready") or not snap.data.get("sourceId"):
        return
    current = read(page)
    if isinstance(current, Snapshot) and current.data.get("ready") and _same_player(current, snap):
        automatic = adaptive.dismiss(code, reason)
        if automatic and automatic.positive is False:
            _apply_vote(page, snap, automatic)


def from_browser(
    context: BrowserContext,
    session: str,
    *,
    code: str | None,
    extended: bool,
    seconds: int,
    known: Callable[[str], bool] | None = None,
    preview: Preview | AdaptivePreview | None = None,
) -> Iterator[Capture]:
    # Открываем только известный домен, без параметров присланной ссылки.
    page = open_page(context, FEED if code is None else f"{FEED}{code}/")
    snap = wait_card(page)
    extra = None
    position = 1
    adaptive = preview if code is None and isinstance(preview, AdaptivePreview) else None
    while True:
        started = monotonic()
        action: Action = "ignored"
        tail: Tail = "none"
        tail_ms = 0
        if code is not None and snap.card.code != code:
            yield Capture(Sample(position, None, "открылась другая публикация"))
            return
        invalid = rejection(snap.card, snap.card)
        vote = (
            adaptive.vote(snap.card.code)
            if adaptive and adaptive.vote and snap.card.code and not invalid
            else None
        )
        if vote and not (vote.positive and _label_reason(snap)):
            # Только явные оценки. Повторный показ не создаёт захвата и задания Codex.
            action = "approved" if vote.positive else "rejected"
            captured = Capture(Sample(position, None, "ролик уже оценён"))
            if vote.positive:
                tail, tail_ms = watch_tail(page, snap, max_seconds=TAIL_LIMIT)
            _apply_vote(page, snap, vote)
        elif reason := _label_reason(snap) or invalid:
            captured = Capture(Sample(position, None, reason))
        elif known and snap.card.code and known(snap.card.code):
            if code is None and preview is not None:
                # Не открываем статистику уже знакомого ролика при быстром просмотре.
                captured = Capture(Sample(position, None, "ролик уже сохранён"))
            else:
                sample, frames = capture_frames(page, session, position, snap)
                captured = Capture(sample, tuple(frames) if sample.observation else ())
        elif adaptive is not None:
            captured, action = _adaptive_capture(page, session, position, snap, seconds, adaptive)
        elif (
            code is None
            and preview is not None
            and not isinstance(preview, AdaptivePreview)
            and (reason := screen(page, snap, preview))
        ):
            captured = Capture(Sample(position, None, reason))
        else:
            captured = record(page, session, position, snap, seconds)
        sample = captured.sample
        if adaptive and not vote and not invalid and not sample.observation:
            _dismiss(page, snap, adaptive, sample)
        if obs := sample.observation:
            if reel_code(obs.source_url) != obs.reel_code or (code and obs.reel_code != code):
                captured = Capture(Sample(position, None, "ссылка на другую публикацию"))
            elif action == "match" and captured.has_audio is not None:
                tail, tail_ms = watch_tail(page, snap, max_seconds=TAIL_LIMIT)
        if adaptive is not None:
            elapsed = round((monotonic() - started) * 1000)
            captured = replace(
                captured, feed=FeedResult(adaptive.policy.rule_id, action, elapsed, tail, tail_ms)
            )
        if extended and captured.sample.observation:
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
    preview: Preview | AdaptivePreview | None = None,
) -> Generator[Capture]:
    with chromium(root / ("chrome" if chrome else "chromium"), chrome=chrome) as context:
        yield from from_browser(
            context,
            session,
            code=code,
            extended=extended,
            seconds=seconds,
            known=known,
            preview=preview,
        )
