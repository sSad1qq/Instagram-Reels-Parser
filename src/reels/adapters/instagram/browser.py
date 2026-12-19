"""Видимый браузер с одним отдельным профилем. Вход выполняет владелец."""

import os
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import BrowserContext, Error, Page, sync_playwright

from reels.adapters.instagram.fields import HOSTS, reel_code
from reels.private import private_mkdir

FEED = "https://www.instagram.com/reels/"
LOGIN = "https://www.instagram.com/accounts/login/"


class BrowserStopped(Exception):
    """Понятная причина остановки без адресов и содержимого страницы."""


class ProfileBusy(BrowserStopped):
    """Chrome ещё держит блокировку отдельного профиля."""


def chrome_executable() -> Path:
    """Вход и последующая проверка должны использовать одну установку Chrome."""
    if sys.platform == "win32":
        for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            directory = os.environ.get(key)
            if directory and Path(directory).is_absolute():
                candidate = Path(directory) / "Google" / "Chrome" / "Application" / "chrome.exe"
                if candidate.is_file():
                    return candidate
    elif sys.platform == "darwin":
        candidate = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if candidate.is_file():
            return candidate
    raise BrowserStopped("Установите Google Chrome и повторите проверку.")


def is_feed(url: str) -> bool:
    parts = urlsplit(url)
    return (
        parts.scheme == "https"
        and parts.netloc in HOSTS
        and (parts.path in {"/reels", "/reels/"} or reel_code(url) is not None)
    )


@contextmanager
def chromium(profile: Path, *, chrome: bool = False) -> Iterator[BrowserContext]:
    private_mkdir(profile, parents=True, exist_ok=True)
    executable = chrome_executable() if chrome and sys.platform == "win32" else None
    try:
        with sync_playwright() as pw:
            context = pw.chromium.launch_persistent_context(
                profile,
                channel="chrome" if chrome and executable is None else None,
                executable_path=executable,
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
            raise ProfileBusy("Профиль занят. Закройте предыдущее окно проверки.") from None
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
    """Владелец входит в отдельном экземпляре Chrome без управления Playwright."""
    executable = chrome_executable()
    private_mkdir(profile, parents=True, exist_ok=True)
    close = (
        "закройте отдельное окно Chrome"
        if sys.platform == "win32"
        else "завершите отдельный Chrome через ⌘Q"
    )
    print(f"Войдите на сайте Instagram. После входа {close}.", flush=True)
    # На Windows Chrome может остаться в фоне и после закрытия последнего окна.
    options = ["--disable-background-mode", "--new-window"] if sys.platform == "win32" else []
    result = subprocess.run(
        [
            str(executable),
            f"--user-data-dir={profile}",
            "--no-first-run",
            "--no-default-browser-check",
            *options,
            LOGIN,
        ],
        stdin=subprocess.DEVNULL,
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
