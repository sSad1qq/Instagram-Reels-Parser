"""Выбор точной кнопки интереса в меню одной подтверждённой публикации."""

import re
from collections.abc import Callable
from pathlib import Path

from playwright.sync_api import Error, Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeout

from reels.adapters.instagram.browser import FEED, BrowserStopped, chromium, is_feed, open_page
from reels.adapters.instagram.feed import _READ, Snapshot, read, wait_card
from reels.adapters.instagram.fields import reel_code, reel_url
from reels.application.probe import rejection

_LABELS = {
    True: re.compile(r"^\s*(?:Interested|Интересно)\s*$", re.I),
    False: re.compile(r"^\s*(?:Not interested|Не ?интересно)\s*$", re.I),
}
_RECEIPTS = {
    True: re.compile(
        r"^(?:We['’]ll suggest more reels like this|Мы будем рекомендовать больше таких видео)"
        r"[.!]?$",
        re.I,
    ),
    False: re.compile(
        r"^(?:We['’]ll suggest fewer reels like this|Мы будем рекомендовать меньше таких видео)"
        r"[.!]?$",
        re.I,
    ),
}


def _confirmed(page: Page, menu: Locator, code: str) -> bool:
    if not is_feed(page.url) or reel_code(page.url) not in (None, code) or menu.count() != 1:
        return False
    links = menu.locator("a[href]:visible").evaluate_all("nodes => nodes.map(a => a.href)")
    return {key for href in links if (key := reel_code(href))} == {code}


def _action(button: Locator, label: re.Pattern[str]) -> bool:
    return (
        button.count() == 1
        and button.is_visible()
        and button.is_enabled()
        and bool(label.fullmatch(button.inner_text(timeout=600)))
        and not button.evaluate("b => !!b.closest('a,form,[data-caption],h1')", timeout=600)
    )


def apply_interest(page: Page, snap: Snapshot, *, positive: bool, claim: Callable[[], bool]) -> str:
    """Без явного подтверждения результата нажатие остаётся неопределённым."""
    code = snap.card.code
    if not code or type(positive) is not bool:
        return "skipped"
    current = read(page)
    if (
        isinstance(current, str)
        or rejection(snap.card, current.card)
        or not snap.data.get("sourceId")
        or current.data.get("sourceId") != snap.data.get("sourceId")
        or current.card.ai_label != snap.card.ai_label
        or (positive and current.card.ai_label)
    ):
        return "skipped"
    original_url = page.url
    handle = page.evaluate_handle(_READ, "menu")
    try:
        more = handle.as_element()
        if not more:
            return "skipped"
        more.click(timeout=2500)
    finally:
        handle.dispose()
    menu = page.locator('[role="dialog"]:visible')
    try:
        opened = menu.first.element_handle(timeout=3500)
    except PlaywrightTimeout:
        return "skipped"
    claimed = False
    try:
        if menu.count() != 1 or not is_feed(page.url):
            raise BrowserStopped("Открыто неожиданное окно Instagram")
        if menu.locator(
            'input[type="password"]:visible, input[autocomplete="one-time-code"]:visible, '
            'iframe[src*="captcha"]:visible'
        ).count():
            raise BrowserStopped("Требуется ручная проверка входа")
        # Ссылка «Перейти к публикации» независимо привязывает меню к ролику.
        menu.locator("a[href]:visible").first.wait_for(state="visible", timeout=1500)
        if not _confirmed(page, menu, code):
            return "skipped"
        label = _LABELS[positive]
        button = menu.get_by_role("button", name=label).or_(
            menu.get_by_role("menuitem", name=label)
        )
        if not _action(button, label):
            return "skipped"
        receipt = page.locator('[role="status"]:visible,[role="alert"]:visible').filter(
            has_text=_RECEIPTS[positive]
        )
        if receipt.count() or not _confirmed(page, menu, code) or not claim():
            return "skipped"
        claimed = True
        if not _confirmed(page, menu, code) or not _action(button, label):
            return "unknown"
        button.click(timeout=1500)
        receipt.first.wait_for(state="visible", timeout=2000)
        return "applied"
    except Error:
        return "unknown" if claimed else "skipped"
    finally:
        # Даже без ссылки закрываем только то меню, которое открыли сами.
        # Не трогаем форму входа и окно, заменившее меню после выбора.
        try:
            if (
                page.url == original_url
                and menu.count() == 1
                and opened.is_visible()
                and not menu.locator("form:visible, input:visible, iframe:visible").count()
                and (not claimed or _confirmed(page, menu, code))
            ):
                page.keyboard.press("Escape")
                menu.first.wait_for(state="hidden", timeout=2000)
        finally:
            opened.dispose()


def dismiss_miss(root: Path, chrome: bool, code: str, claim: Callable[[], bool]) -> str:
    """После оценки открываем только исходный Reel, без записи и перехода к следующему."""
    reel_url(code)
    with chromium(root / ("chrome" if chrome else "chromium"), chrome=chrome) as context:
        page = open_page(context, f"{FEED}{code}/")
        snap = wait_card(page)
        if snap.card.code != code or rejection(snap.card, snap.card) or not snap.data.get("ready"):
            return "skipped"
        return apply_interest(page, snap, positive=False, claim=claim)
