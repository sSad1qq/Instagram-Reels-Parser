"""Один показ за раз. При потере входа или остановке ленты сеанс завершается."""

from dataclasses import dataclass, replace
from datetime import UTC, datetime
from importlib.resources import files
from time import monotonic
from typing import Any

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from reels.adapters.instagram.browser import BrowserStopped, is_feed
from reels.adapters.instagram.fields import parse_metric, reel_code
from reels.application.collector import MediaFile
from reels.application.probe import FRAME_COUNT, Audio, Card, Media, Sample, bind

_READ = files("reels.adapters.instagram").joinpath("card.js").read_text(encoding="utf-8")


@dataclass(frozen=True)
class Snapshot:
    card: Card
    data: dict[str, Any]


def read(page: Page) -> Snapshot | str:
    if not is_feed(page.url):
        raise BrowserStopped("Открыта другая страница. Проверьте вход в Instagram.")
    data = page.evaluate(_READ)
    if "stop" in data:
        raise BrowserStopped(data["stop"])
    if "wait" in data:
        return str(data["wait"])
    # Текущий адрес дополняет видимые ссылки, но не разрешает конфликт между ними.
    links = [url for url in [*data["canonical"], data["path"]] if reel_code(url)]
    codes = {reel_code(url) for url in links}
    code = reel_code(links[0]) if len(codes) == 1 else None
    dates = {stamp for key, stamp in data["dates"] if key == code}
    card = Card(
        element=data["element"],
        code=code,
        url=links[0] if code else "",
        conflict=len(codes) > 1,
        authors=tuple(data["authors"]),
        caption=data["caption"],
        published_at=dates.pop() if len(dates) == 1 else None,
        likes=parse_metric(data["likes"]),
        comments=parse_metric(data["comments"]),
        reposts=parse_metric(data["reposts"]),
        shares=parse_metric(data["shares"]),
        ai_label=data.get("aiLabel"),
        views=parse_metric(data["views"]),
    )
    return Snapshot(card, data)


def wait_card(page: Page, previous: Card | None = None, timeout: float = 15) -> Snapshot:
    end = monotonic() + timeout
    last: Snapshot | None = None
    stable_since = 0.0
    reason = "Лента не меняется"
    while monotonic() < end:
        current = read(page)
        if isinstance(current, str):
            last = None
            reason = current
        elif (
            previous
            and current.card.element == previous.element
            and current.card.code == previous.code
        ):
            last = None
            reason = "Лента не меняется"
        else:
            if last is None or last.card != current.card:
                stable_since = monotonic()
            last = current
            delay = (
                0.6 if current.card.code and current.card.authors and current.data["ready"] else 3.0
            )
            if monotonic() - stable_since >= delay:
                return current
            reason = "Карточка не стабилизировалась"
        page.wait_for_timeout(200)
    raise BrowserStopped(reason)


def media_check(start: Snapshot, end: Snapshot) -> Media:
    a, b = start.data, end.data
    moving = b["frames"] > a["frames"] or b["clock"] > a["clock"] + 0.05
    pixels_known = a["pixels"] is not None and b["pixels"] is not None
    audio: Audio = "unknown"
    if b["audioBytes"] > 0:
        audio = "decoded"
    elif b["hasAudio"]:
        audio = "track"
    return Media(
        playing=bool(b["ready"] and moving),
        different_frames=a["pixels"] != b["pixels"] if pixels_known else None,
        audio=audio,
    )


def publication_link(page: Page, expected: Card) -> str | None:
    """Независимая ссылка из карточки или из её меню. Буфер обмена не нужен."""
    current = read(page)
    if isinstance(current, str) or current.card != expected or not expected.code:
        return None
    if any(reel_code(href) == expected.code for href in current.data["canonical"]):
        return expected.url
    # В Reels адрес браузера переключается отдельно от элементов карточки.
    # Открываем только кнопку «Ещё» активного плеера, не выбирая пунктов меню.
    handle = page.evaluate_handle(_READ, "menu")
    try:
        more = handle.as_element()
        if not more:
            return None
        more.click(timeout=2500)
    finally:
        handle.dispose()
    dialog = page.locator('[role="dialog"]:visible')
    dialog.first.wait_for(state="visible", timeout=3500)
    if dialog.count() != 1 or not is_feed(page.url):
        raise BrowserStopped("Открыто неожиданное окно Instagram")
    try:
        dialog.locator('a[href*="/reel/"],a[href*="/reels/"]').first.wait_for(
            state="visible", timeout=3500
        )
    except PlaywrightTimeout:
        raise BrowserStopped("В меню нет ссылки на публикацию.") from None
    links = dialog.locator("a[href]:visible").evaluate_all(
        "nodes => nodes.map(a => a.origin + a.pathname)"
    )
    urls = [url for url in links if reel_code(url)]
    if not urls:
        raise BrowserStopped("В меню нет ссылки на публикацию. Проверка остановлена.")
    page.keyboard.press("Escape")
    dialog.first.wait_for(state="hidden", timeout=3500)
    if {reel_code(url) for url in urls} != {expected.code}:
        return None
    after = read(page)
    if isinstance(after, str) or after.card != expected:
        return None
    return str(urls[0])


def capture(
    page: Page, session_id: str, position: int, start: Snapshot
) -> tuple[Sample, list[bytes]]:
    sample, frames = capture_frames(page, session_id, position, start)
    return sample, [f.data for f in frames]


def capture_frames(
    page: Page, session_id: str, position: int, start: Snapshot, *, span: float = 0
) -> tuple[Sample, list[MediaFile]]:
    """Короткая покадровая запись плеера и его счётчиков, без остальной страницы."""
    at = datetime.now(UTC)
    frames: list[MediaFile] = []
    began = monotonic()
    current = start
    for index in range(FRAME_COUNT):
        if span:
            # Распределяем шесть кадров по записи, оставляя запас перед концом видео.
            target = began + span * (index + 0.25) / FRAME_COUNT
            page.wait_for_timeout(max(0, (target - monotonic()) * 1000))
        elif index:
            page.wait_for_timeout(300)
        before = read(page)
        if isinstance(before, str) or before.card != start.card:
            return Sample(position, None, "изменение перед захватом"), []
        image = page.screenshot(
            clip=before.data["clip"], type="jpeg", quality=78, scale="css", timeout=5_000
        )
        after = read(page)
        if isinstance(after, str) or after.card != before.card:
            return Sample(position, None, "изменение во время захвата"), []
        current = after
        clock = round(before.data["clock"] * 1000)
        frames.append(MediaFile(index + 1, clock, image))
    if span:
        # Дожидаемся конца записи до открытия меню, которое может приостановить плеер.
        page.wait_for_timeout(max(0, (began + span - monotonic()) * 1000))
    sample = bind(session_id, position, at, start.card, current.card, media_check(start, current))
    if sample.observation:
        link = publication_link(page, current.card)
        if not link:
            return Sample(position, None, "ссылка карточки не подтверждена"), []
        sample = replace(sample, observation=replace(sample.observation, source_url=link))
    return sample, frames


def next_card(page: Page, previous: Card) -> Snapshot:
    current = read(page)
    if current == "Не удалось выделить один плеер":
        # Прокрутка уже могла начаться, дожидаемся следующего устойчивого плеера.
        return wait_card(page, previous)
    if isinstance(current, str):
        raise BrowserStopped(current)
    # Не пролистываем второй раз, если за время захвата карточка уже сменилась.
    if current.card.element == previous.element and current.card.code == previous.code:
        page.keyboard.press("ArrowDown")
    return wait_card(page, previous)
