"""Полный проход мастера в Chromium. Браузер общается только с временным сервером."""

import os
import unittest
from collections.abc import Callable
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest.mock import patch

from reels.adapters.sqlite.database import open_database
from reels.private import make_private, private_mkdir
from reels.runtime import setup_accounts, setup_install
from reels.runtime import setup_web as web
from reels.runtime.bot import Settings
from reels.runtime.config import WORKERS, Config, Location

_ENABLED = os.getenv("REELS_BROWSER_TESTS") == "1" and find_spec("playwright") is not None


@unittest.skipUnless(_ENABLED, "Для проверки мастера нужны Playwright и Chromium")
class SetupBrowserTests(unittest.TestCase):
    def setUp(self) -> None:
        from playwright.sync_api import sync_playwright

        home = Path(self.enterContext(TemporaryDirectory())).resolve()
        private_mkdir(home / "data")
        self.loc = Location(home / "data", None)
        self.server = self.enterContext(web.LocalServer(web.Wizard(self.loc)))
        thread = Thread(target=self.server.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)
        self.pair = Event()
        self.addCleanup(self.pair.set)
        self.enterContext(patch.object(web, "find_spec", return_value=True))
        self.enterContext(patch.object(setup_install, "codex_available", return_value=True))
        self.enterContext(patch.object(setup_accounts, "instagram"))
        self.enterContext(patch.object(setup_accounts, "telegram", side_effect=self.bind))
        self.mock_codex = self.enterContext(
            patch.object(setup_accounts, "codex", side_effect=self.link)
        )
        child = self.enterContext(patch.object(web, "_launch")).return_value
        child.poll.return_value = None
        self.enterContext(patch.object(web, "activity", side_effect=self.active))
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page(viewport={"width": 1280, "height": 820})
        self.page.set_default_timeout(5000)
        self.errors: list[str] = []
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.page.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith(self.server.origin + "/")
                else route.abort()
            ),
        )
        self.page.goto(self.server.url)

    def bind(self, loc: Location, token: str, link: Callable[[str], None]) -> None:
        link("https://t.me/example_bot?start=test")
        if not self.pair.wait(10):
            raise ValueError("Нет подтверждения")
        with open_database(loc.data / "reels.sqlite3"):
            pass
        Settings(token, 123, None).save(loc.root / "telegram.json")

    def link(self, loc: Location, **kwargs: object) -> None:
        marker = loc.root / "codex.linked"
        marker.touch(mode=0o600)
        make_private(marker)

    def active(self, data: Path) -> dict[str, bool]:
        return dict.fromkeys(("run", *WORKERS), self.server.wizard.process is not None)

    def accounts(self) -> None:
        p = self.page
        p.locator("#login").wait_for()
        windows = os.name == "nt"
        self.assertEqual(
            p.locator("#platform").text_content(), "для Windows" if windows else "для Mac"
        )
        self.assertEqual(p.locator("#closeKey").text_content(), "Alt + F4" if windows else "⌘ Q")
        self.assertNotIn(self.server.key, p.url)
        p.locator("#login").click()
        p.locator("#token").fill("fake-value")
        p.locator("#pair").click()
        p.locator("#openBot").wait_for()
        self.assertEqual(
            p.locator("a[href]").evaluate_all("links => links.map(a => a.href)"),
            ["https://t.me/BotFather", "https://t.me/example_bot?start=test"],
        )
        self.assertEqual(p.locator("#token").input_value(), "")
        self.pair.set()
        p.locator("#codex").wait_for()
        self.assertFalse(p.locator("#openBot").get_attribute("href"))

    def test_codex_permissions_restart_and_stop(self) -> None:
        p = self.page
        self.accounts()
        p.locator("#codex").click()
        p.locator("#size").fill("4")
        self.assertTrue(self.mock_codex.call_args.kwargs["login"])
        p.locator("#delivery").check()
        p.locator("#schedule button[type=submit]").click()
        p.locator("#send").check()
        p.locator("#start").click()
        p.locator("#error").wait_for()
        self.assertIn("Codex", p.locator("#error").inner_text())
        p.locator("#share").check()
        p.locator("#send").check()
        p.locator("#start").click()
        p.locator("#stop").wait_for()
        self.assertIn("Ctrl+C", p.locator("#liveHint").inner_text())
        self.assertFalse(self.mock_codex.call_args.kwargs["login"])
        p.locator("#stop").click()
        p.locator("#start").wait_for()
        self.server.wizard = web.Wizard(self.loc)
        p.reload()
        p.locator("#start").wait_for()
        self.assertFalse(p.locator("#send").is_checked())
        self.assertEqual(Config.load(self.loc.config).session_size, 4)
        self.assertFalse(self.errors)

    def test_mac_app_layout_and_controls(self) -> None:
        p = self.page
        self.server.wizard.mac_app = True
        p.reload()
        p.locator("html.mac-app #login").wait_for()
        for width, height in ((768, 540), (960, 690)):
            p.set_viewport_size({"width": width, "height": height})
            self.assertTrue(
                p.locator("main").evaluate(
                    """main => {
                      const box = main.getBoundingClientRect();
                      const style = getComputedStyle(main);
                      return box.left === 0 && box.top === 0 && box.width === innerWidth
                        && box.height >= innerHeight && style.borderRadius === "0px"
                        && style.boxShadow === "none";
                    }"""
                )
            )
        self.accounts()
        p.locator("#manual").click()
        p.locator("#schedule button[type=submit]").click()
        p.locator("#start").click()
        p.locator("#stop").wait_for()
        self.assertIn("Оставьте Reels открытым", p.locator("#liveHint").inner_text())
        self.assertNotRegex(p.locator("body").inner_text(), r"вкладк|Ctrl\+C|окн. запуска")
        p.locator("#stop").click()
        p.locator("#start").wait_for()
        p.route("**/api/start", lambda route: route.fulfill(status=403))
        p.locator("#start").click()
        p.locator("#error").wait_for()
        self.assertIn("Откройте Reels заново", p.locator("#error").inner_text())
        self.assertFalse(self.errors)

    def test_manual_schedule_mobile(self) -> None:
        p = self.page
        p.set_viewport_size({"width": 375, "height": 760})
        self.accounts()
        p.locator("#manual").click()
        p.locator("#addTime").click()
        p.locator("#time2").fill("10:00")
        p.locator("#schedule button[type=submit]").click()
        p.locator("#error").wait_for()
        self.assertIn("разное", p.locator("#error").inner_text())
        p.locator("#time2").fill("23:45")
        self.assertTrue(p.evaluate("document.documentElement.scrollWidth <= innerWidth"))
        p.locator("#schedule button[type=submit]").click()
        p.locator("#start").wait_for()
        self.assertTrue(p.locator("#share").is_hidden())
        cfg = Config.load(self.loc.config)
        self.assertTrue(cfg.manual_review)
        self.assertEqual(cfg.collect_at, ("10:00", "16:30", "23:45"))
        self.mock_codex.assert_not_called()
        self.assertFalse(self.errors)
