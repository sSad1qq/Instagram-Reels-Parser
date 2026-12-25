"""Меню рекомендаций в локальном Chromium с подменой всех сетевых запросов."""

import json
import os
import unittest
from contextlib import nullcontext
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

from .test_preferences import PreferenceFixture

if TYPE_CHECKING:
    from playwright.sync_api import Browser


MORE = "We'll suggest more reels like this"
FEWER = "We'll suggest fewer reels like this"
LINK = '<a href="/reel/Ab11/">Go to post</a>'

# Записываем все клики, даже по ошибочно выбранной ссылке, подписи или соседней карточке.
MENU = """({link, buttons, toast}) => {
    window.actions = [];
    const active = document.querySelector("article");
    const more = document.createElement("button");
    more.setAttribute("aria-label", "More options");
    more.innerText = "...";
    active.append(more);
    document.querySelector("article + article").append(more.cloneNode(true));
    const dialog = document.createElement("div");
    dialog.setAttribute("role", "dialog");
    dialog.innerHTML = link + buttons;
    document.addEventListener("keydown", e => {
        if (e.key === "Escape") dialog.remove();
    });
    document.addEventListener("click", e => {
        e.preventDefault();
        if (more.contains(e.target)) {
            window.actions.push("menu");
            document.body.append(dialog);
            return;
        }
        const button = e.target.closest('button,[role="button"],[role="menuitem"]');
        window.actions.push(dialog.contains(button) ? button.innerText : "other");
        dialog.remove();
        if (toast) {
            const status = document.createElement("div");
            status.setAttribute("role", "status");
            status.innerText = toast;
            document.body.append(status);
        }
    }, true);
}"""


@unittest.skipUnless(os.getenv("REELS_BROWSER_TESTS") == "1", "нужен тестовый Chromium")
class InstagramInterestsTests(unittest.TestCase):
    browser: "Browser"

    @classmethod
    def setUpClass(cls) -> None:
        from playwright.sync_api import sync_playwright

        pw = cls.enterClassContext(sync_playwright())
        cls.browser = cls.enterClassContext(pw.chromium.launch())

    def check_action(
        self,
        buttons: str,
        *,
        positive: bool = True,
        link: str = LINK,
        allow: bool = True,
        toast: str = "",
        changed: bool = False,
        check_next: bool = False,
        login_prompt: bool = False,
        expected: str = "skipped",
        clicked: str | None = None,
    ) -> None:
        from reels.adapters.instagram.browser import FEED, BrowserStopped
        from reels.adapters.instagram.feed import next_card, read
        from reels.adapters.instagram.interests import apply_interest

        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text(encoding="utf-8")
        with self.browser.new_context(offline=True) as context:
            page = context.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
            page.goto(FEED)
            page.evaluate(MENU, {"link": link, "buttons": buttons, "toast": toast})
            page.wait_for_function("document.querySelector('video').readyState >= 2")
            snap = read(page)
            assert not isinstance(snap, str)
            self.assertEqual(snap.card.code, "Ab11")
            if changed:
                page.keyboard.press("ArrowDown")

            def claim() -> bool:
                page.evaluate("window.actions.push('claim')")
                return allow

            if login_prompt:
                with self.assertRaisesRegex(BrowserStopped, "проверка входа"):
                    apply_interest(page, snap, positive=positive, claim=claim)
                self.assertEqual(page.evaluate("window.actions"), ["menu"])
                self.assertTrue(page.get_by_role("dialog").is_visible())
                return

            result = apply_interest(page, snap, positive=positive, claim=claim)
            actions = [] if changed else ["menu"]
            if clicked is not None or not allow:
                actions.append("claim")
            if clicked is not None:
                actions.append(clicked)
            self.assertEqual(page.evaluate("window.actions"), actions)
            self.assertEqual(result, expected)
            if check_next:
                self.assertEqual(next_card(page, snap.card).card.code, "Next")

    def test_exact_choice_and_matching_status_in_both_directions(self) -> None:
        for label, role, positive in (
            ("Interested", "button", True),
            ("Not interested", "menuitem", False),
            ("ИНТЕРЕСНО", "menuitem", True),
            ("Не интересно", "button", False),
            ("неинтересно", "menuitem", False),
        ):
            with self.subTest(label=label):
                self.check_action(
                    f'<div role="{role}"><span>{label}</span></div>',
                    positive=positive,
                    toast=MORE if positive else FEWER,
                    expected="applied",
                    clicked=label,
                )

    def test_opposite_label_and_plain_text_are_not_actions(self) -> None:
        self.check_action("<button>Not interested</button>")
        self.check_action("<button>Interested</button>", positive=False)
        self.check_action('<button aria-label="Interested">Not interested</button>')
        self.check_action("<p data-caption>Interested</p><button>Interested in this</button>")
        self.check_action('<div data-caption><div role="button">Interested</div></div>')
        self.check_action("<button>Save</button><button hidden>Interested</button>")
        self.check_action('<button>Interested</button><div role="menuitem">Interested</div>')

    def test_link_must_identify_the_same_reel(self) -> None:
        for link in ("", '<a href="/reel/ab11/">Other</a>', LINK + '<a href="/reel/X/">X</a>'):
            with self.subTest(link=link):
                self.check_action("<button>Interested</button>", link=link, check_next=True)
        self.check_action("<button>Interested</button>", changed=True)

    def test_refused_claim_prevents_click(self) -> None:
        self.check_action("<button>Interested</button>", allow=False, toast=MORE)

    def test_login_prompt_is_not_dismissed_as_a_menu(self) -> None:
        self.check_action('<input type="password">', link="", login_prompt=True)

    def test_existing_status_is_not_a_new_confirmation(self) -> None:
        self.check_action(f'<div role="status">{MORE}</div><button>Interested</button>')

    def test_closed_menu_without_matching_status_cannot_confirm_the_click(self) -> None:
        for toast in ("", FEWER):
            with self.subTest(toast=toast):
                self.check_action(
                    "<button>Interested</button>",
                    toast=toast,
                    expected="unknown",
                    clicked="Interested",
                )


@unittest.skipUnless(
    os.getenv("REELS_BROWSER_TESTS") == "1" and find_spec("numpy"), "нужны Chromium и media"
)
class AutomaticMenuTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        from playwright.sync_api import sync_playwright

        # Сеть отключена даже для адреса Instagram. В меню доступны оба направления.
        pw = self.enterContext(sync_playwright())
        browser = self.enterContext(pw.chromium.launch())
        self.context = self.enterContext(browser.new_context(offline=True))
        self.page = self.context.new_page()
        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text(encoding="utf-8")
        options = {
            "link": LINK,
            "buttons": "<button>Interested</button><button>Не интересно</button>",
            "toast": FEWER,
        }
        body += (
            "<script>document.querySelector('article').insertAdjacentHTML("
            "'beforeend', '<button>AI content</button>');"
            f"({MENU})({json.dumps(options)});</script>"
        )
        self.page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))

    def test_from_feed_to_claim_and_receipt(self) -> None:
        from reels.adapters.instagram.collector import from_browser
        from reels.adapters.sqlite.preferences import configure
        from reels.runtime.bot import Settings
        from reels.runtime.collector import feed_preview
        from reels.runtime.config import Location

        self.add("Example")
        self.rate("Example", "yes")
        configure(self.db, self.owner, focus="english-innuendo")
        Settings("token", self.owner, "test").save(self.home / "telegram.json")
        for enabled, clicks in ((False, []), (True, ["menu", "Не интересно"]), (True, [])):
            with patch("reels.adapters.media.preview.load_model"):
                preview = feed_preview(
                    self.db,
                    Location(self.home, "test"),
                    adapt_feed=True,
                    apply_interests=True,
                    reject_mismatches=enabled,
                )
            capture = next(
                from_browser(
                    self.context,
                    "test",
                    code=None,
                    extended=False,
                    seconds=5,
                    preview=preview,
                )
            )
            self.assertIsNone(capture.sample.observation)
            self.assertEqual(self.page.evaluate("window.actions"), clicks)
        rows = self.db.execute("SELECT reel_code, reason, status FROM auto_interest_attempts")
        self.assertEqual([tuple(r) for r in rows], [("Ab11", "ai", "applied")])
        self.assertIsNone(self.feedback.current("Ab11"))

    def test_delayed_action_is_bound_to_original_reel(self) -> None:
        from reels.adapters.instagram.interests import dismiss_miss

        claim = Mock(return_value=True)
        with patch(
            "reels.adapters.instagram.interests.chromium", return_value=nullcontext(self.context)
        ):
            self.assertEqual(dismiss_miss(self.home, False, "Wrong", claim), "skipped")
            claim.assert_not_called()
            self.assertEqual(dismiss_miss(self.home, False, "Ab11", claim), "applied")
            self.assertEqual(self.page.evaluate("window.actions"), ["menu", "Не интересно"])
            claim.assert_called_once()
