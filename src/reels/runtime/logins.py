"""Явная проверка двух сохранённых входов без записи роликов и вызова модели."""

import sys
from pathlib import Path
from time import sleep

from reels.adapters.codex.cli import Codex
from reels.application.judge import ExecutionError, Paused
from reels.runtime.locks import process_lock


def _instagram(root: Path, chrome: bool, *, login: bool = False) -> str:
    from reels.adapters.instagram.browser import (
        FEED,
        BrowserStopped,
        ProfileBusy,
        chrome_login,
        chromium,
        open_page,
    )
    from reels.adapters.instagram.feed import wait_card

    profile = root / ("chrome" if chrome else "chromium")
    if not login and not profile.is_dir():
        return "no_profile"
    try:
        with process_lock(root / "collector.lock"):
            if login:
                chrome_login(profile)
            # После закрытия окна Chrome в Windows профиль не всегда свободен сразу.
            attempts = 4 if login and sys.platform == "win32" else 1
            for attempt in range(attempts):
                try:
                    with chromium(profile, chrome=chrome) as context:
                        snap = wait_card(open_page(context, FEED))
                        if snap.card.code and snap.card.authors and snap.data["ready"]:
                            return "ok"
                        return "unconfirmed"
                except ProfileBusy:
                    if attempt + 1 < attempts:
                        sleep(0.5)
            return "busy"
    except BrowserStopped as exc:
        return "login_required" if "вход" in str(exc).lower() else "unavailable"
    except ValueError:
        return "busy"


def check_logins(root: Path, *, chrome: bool) -> dict[str, object]:
    result: dict[str, object] = {}
    for attempt in ("first", "restart"):
        try:
            with process_lock(root / "judge.lock"):
                Codex(root).check_login()
            codex = "ok"
        except Paused:
            codex = "login_required"
        except (ExecutionError, OSError, ValueError):
            codex = "unavailable"
        instagram = _instagram(root, chrome)
        result[attempt] = {"instagram": instagram, "codex": codex}
        if instagram != "ok":
            break
    return {**result, "ok": all(v == {"instagram": "ok", "codex": "ok"} for v in result.values())}
