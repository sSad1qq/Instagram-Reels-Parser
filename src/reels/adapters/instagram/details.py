"""Два открытых представления Instagram для уже проверенного кода ролика."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.resources import files
from time import monotonic
from typing import Any
from urllib.parse import urlsplit

from playwright.sync_api import Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from reels.adapters.instagram.browser import BrowserStopped
from reels.adapters.instagram.fields import parse_metric, reel_code
from reels.application.probe import Sample
from reels.domain.statistics import Details, instant, publication_date

_READ = files("reels.adapters.instagram").joinpath("details.js").read_text(encoding="utf-8")
POST_SECONDS = 12
PROFILE_SECONDS = 16
MAX_SCROLLS = 8
MAX_AUTHORS = 2


@dataclass(frozen=True)
class _Result:
    reason: str | None = None
    value: str | None = None
    image: bytes | None = None
    scrolls: int = 0


def _read(page: Page, code: str, author: str | None) -> dict[str, Any]:
    if urlsplit(page.url).netloc != "www.instagram.com":
        raise BrowserStopped("Неожиданный переход при проверке статистики")
    data: dict[str, Any] = page.evaluate(_READ, {"code": code, "author": author})
    if data.get("stop"):
        raise BrowserStopped("Instagram требует ручной проверки. Сбор статистики остановлен.")
    return data


def _lookup(page: Page, code: str, author: str | None, end: float) -> _Result:
    path = f"{author}/reels/" if author else f"p/{code}/"
    count = 0
    reason = "истекло время ожидания"
    try:
        response = page.goto(
            "https://www.instagram.com/" + path,
            wait_until="domcontentloaded",
            timeout=max(1, int((end - monotonic()) * 1000)),
        )
        if response and not response.ok:
            if response.status in (404, 410):
                return _Result("страница недоступна")
            raise BrowserStopped(f"Instagram ответил HTTP {response.status}. Проверка остановлена.")
        # У левого края может раскрыться боковое меню поверх первого столбца.
        page.mouse.move((page.viewport_size or {"width": 1200})["width"] - 16, 5)
        last_tile = None
        next_scroll = 0.0
        while monotonic() < end:
            data = _read(page, code, author)
            if "error" in data:
                return _Result(data["error"], scrolls=count)
            if (value := data.get("value")) is not None:
                if author and parse_metric(value) is None:
                    return _Result("неизвестный формат просмотров", scrolls=count)
                if not author and not publication_date(value):
                    return _Result("неизвестный формат даты публикации")
                page.wait_for_timeout(300)
                if _read(page, code, author) != data:
                    reason = "изменение во время сверки"
                    continue
                image = page.screenshot(
                    clip=data["clip"],
                    type="jpeg",
                    quality=90,
                    scale="css",
                    timeout=max(1, int((end - monotonic()) * 1000)),
                )
                if _read(page, code, author) == data:
                    return _Result(None, value, image, count)
                reason = "изменение во время сверки"
            elif "scroll" in data:
                reason = "код не найден в сетке"
                now = monotonic()
                # Проверяем каждую подгрузку до следующей прокрутки.
                if now >= next_scroll:
                    if last_tile == data["scroll"] and now < next_scroll + 1.0:
                        page.wait_for_timeout(180)
                        continue
                    if count >= MAX_SCROLLS:
                        break
                    last_tile = data["scroll"]
                    page.mouse.wheel(0, 1150)
                    count += 1
                    next_scroll = now + 0.85
            else:
                reason = data["wait"]
            page.wait_for_timeout(180)
    except PlaywrightTimeout:
        # Нельзя продолжать на незавершённой странице или после перехода на вход.
        if re.match(
            r"/(?:accounts|challenge|checkpoint|suspended|captcha)(?:/|$)", urlsplit(page.url).path
        ):
            raise BrowserStopped("Требуется ручная проверка входа") from None
        return _Result("истекло время ожидания", scrolls=count)
    if reason == "вход не подтверждён":
        raise BrowserStopped("Не подтверждён вход при проверке статистики")
    return _Result(reason, scrolls=count)


def collect_details(
    page: Page, row: Sample, *, views_only: bool = False
) -> tuple[Details, dict[str, bytes]]:
    """Для сохранённой записи можно проверить только счётчик, без открытия публикации."""
    obs = row.observation
    if not obs or reel_code(obs.source_url) != obs.reel_code:
        raise ValueError("Для поиска нужна подтверждённая ссылка на Reel")
    code = obs.reel_code
    start = monotonic()
    evidence: dict[str, bytes] = {}
    pages = scrolls = 0
    post, grid = _Result(), _Result()
    post_checked = views_checked = None
    matched_author = None
    if not views_only and not instant(row.published_at):
        pages += 1
        post = _lookup(page, code, None, start + POST_SECONDS)
        post_checked = datetime.now(UTC)
        if post.image:
            evidence["date"] = post.image

    if obs.views is None:
        grid = _Result("нет подходящего автора")
        end = monotonic() + PROFILE_SECONDS
        authors = obs.authors[:MAX_AUTHORS]
        for index, name in enumerate(authors):
            if not re.fullmatch(r"[a-zA-Z0-9._]{1,30}", name) or name in {".", ".."}:
                continue
            now = monotonic()
            if now >= end:
                break
            pages += 1
            grid = _lookup(page, code, name, now + (end - now) / (len(authors) - index))
            views_checked = datetime.now(UTC)
            scrolls += grid.scrolls
            if grid.image:
                matched_author = index
                evidence["views"] = grid.image
                break
    return Details(
        post_time=post.value,
        post_checked_at=post_checked,
        post_reason=post.reason,
        profile_views=parse_metric(grid.value),
        views_checked_at=views_checked,
        views_reason=grid.reason,
        author_index=matched_author,
        pages=pages,
        scrolls=scrolls,
        elapsed_ms=round((monotonic() - start) * 1000),
    ), evidence
