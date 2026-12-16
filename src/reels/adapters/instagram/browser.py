"""Видимый браузер с одним отдельным профилем. Вход выполняет владелец."""

import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Error, Page, sync_playwright

from reels.adapters.instagram.fields import HOSTS, reel_code

FEED = "https://www.instagram.com/reels/"
LOGIN = "https://www.instagram.com/accounts/login/"


class BrowserStopped(Exception):
    """Понятная причина остановки без адресов и содержимого страницы."""


def is_feed(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc in HOSTS
        and (parts.path in {"/reels", "/reels/"} or reel_code(url) is not None)
    )


@contextmanager
def chromium(profile: Path, *, chrome: bool = False) -> Iterator[BrowserContext]:
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    try:
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile,
                channel="chrome" if chrome else None,
                # Для установленного Chrome оставляем штатное хранилище macOS,
                # как при ручном запуске этого же отдельного профиля.
                ignore_default_args=["--use-mock-keychain", "--password-store=basic"]
                if chrome and sys.platform == "darwin"
                else None,
                headless=False,
                chromium_sandbox=True,
                accept_downloads=False,
                viewport={"width": 1200, "height": 780},
            )
            context.set_default_timeout(8_000)
            try:
                yield context
            finally:
                context.close()
    except Error as exc:
        # В сообщениях Playwright могут оказаться параметры навигации и пути профиля.
        if "Executable doesn't exist" in str(exc):
            raise BrowserStopped(
                "Установите Chromium командой playwright install chromium"
            ) from None
        if "ProcessSingleton" in str(exc) or "SingletonLock" in str(exc):
            raise BrowserStopped("Профиль занят. Закройте предыдущее окно проверки.") from None
        raise BrowserStopped("Окно закрыто или браузер не ответил. Проверка остановлена.") from None


def open_page(context: BrowserContext, url: str) -> Page:
    page = context.pages[0] if context.pages else context.new_page()
    try:
        response = page.goto(url, wait_until="domcontentloaded", timeout=45_000)
    except Error:
        raise BrowserStopped("Не удалось открыть Instagram. Проверьте соединение.") from None
    if response and not response.ok:
        raise BrowserStopped(f"Instagram ответил HTTP {response.status}. Проверка остановлена.")
    return page


def chrome_login(profile: Path) -> None:
    """На Mac можно войти вручную в установленном Chrome без управления Playwright."""
    executable = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    if sys.platform != "darwin" or not executable.is_file():
        raise BrowserStopped("Для этого варианта нужен установленный Google Chrome на Mac.")
    profile.mkdir(parents=True, mode=0o700, exist_ok=True)
    print(
        "Войдите на сайте Instagram. После входа завершите отдельный Chrome через ⌘Q.", flush=True
    )
    result = subprocess.run(
        [
            str(executable),
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            LOGIN,
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode:
        raise BrowserStopped("Chrome завершился с ошибкой. Проверьте окно браузера.")


def manual_login(profile: Path) -> None:
    with chromium(profile) as context:
        page = open_page(context, LOGIN)
        print(
            "Войдите на сайте Instagram и закройте окно после входа. "
            "Проверка ленты запускается отдельно.",
            flush=True,
        )
        while not page.is_closed():
            try:
                page.wait_for_timeout(500)
            except Error:
                if not page.is_closed():
                    raise
