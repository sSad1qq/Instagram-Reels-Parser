"""Настоящее окно Chromium и временная SQLite, без доступа к личной базе и сети."""

import os
import socket
import unittest
from dataclasses import replace
from datetime import timedelta
from importlib.util import find_spec
from threading import Thread

from reels.adapters.sqlite.storage import save_sample
from reels.application.probe import Sample
from reels.domain.observation import Metric

from .test_collector import example
from .test_preferences import PreferenceFixture
from .test_viewer import AVAILABLE, add_video

_ENABLED = (
    AVAILABLE
    and os.environ.get("REELS_BROWSER_TESTS") == "1"
    and find_spec("playwright") is not None
    and find_spec("numpy") is not None
)


@unittest.skipUnless(_ENABLED, "Нужны сборка viewer, extras viewer, media, probe и Chromium")
class ViewerBrowserTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        import uvicorn
        from playwright.sync_api import sync_playwright

        from reels.runtime.viewer import create_app

        add_video(self, "Local")
        add_video(self, "Other")
        self.rate("Local", "no", "style")
        self.rate("Other", "yes")
        obs = example("again", "Local").sample.observation
        assert obs
        later = replace(
            obs,
            authors=("another",),
            views=None,
            likes=Metric(raw="10", value=10),
            comments=Metric(raw="5", value=5),
            observed_at=obs.observed_at + timedelta(days=1),
        )
        save_sample(self.db, "again", Sample(1, later, None, caption="Лес зимой"))
        address = self.enterContext(socket.socket())
        address.bind(("127.0.0.1", 0))
        address.listen()
        app = create_app(self.data, "test")
        server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="error"))
        thread = Thread(target=server.run, kwargs={"sockets": [address]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, "should_exit", True)
        playwright = self.enterContext(sync_playwright())
        browser = playwright.chromium.launch()
        self.addCleanup(browser.close)
        self.page = browser.new_page(
            viewport={"width": 1280, "height": 800}, timezone_id="America/Los_Angeles"
        )
        self.page.set_default_timeout(6000)
        self.errors: list[str] = []
        self.page.on("pageerror", lambda e: self.errors.append(str(e)))
        self.page.on("console", lambda m: self.errors.append(m.text) if m.type == "error" else None)
        self.page.route(
            "**/*",
            lambda route: (
                route.continue_()
                if route.request.url.startswith("http://127.0.0.1:")
                else route.abort()
            ),
        )
        self.page.goto(f"http://127.0.0.1:{address.getsockname()[1]}/")
        self.page.locator(".gallery article").first.wait_for()

    def tearDown(self) -> None:
        self.assertEqual(self.errors, [])
        super().tearDown()

    def click(self, name: str) -> None:
        self.page.get_by_role("button", name=name, exact=True).first.click()

    def test_gallery_table_filters_analytics_and_live_refresh(self) -> None:
        from playwright.sync_api import expect

        page = self.page
        cards = page.locator(".gallery article")
        expect(cards).to_have_count(2)
        page.keyboard.press("/")
        page.keyboard.type("another")
        expect(cards).to_have_count(1)
        expect(cards.first.locator("a")).to_have_attribute(
            "href", "https://www.instagram.com/reel/Local/"
        )
        page.keyboard.press("Escape")
        self.click("Фильтры")
        page.get_by_label("Лайки от").fill("5")
        page.get_by_label("Повторные показы").check()
        self.click("Применить")
        expect(cards).to_have_count(1)
        self.click("Таблица")
        expect(page.locator("tbody tr")).to_have_count(1)
        expect(page.locator("tbody")).to_contain_text("Подача")
        self.click("Сбросить")
        expect(page.locator("tbody tr")).to_have_count(2)
        page.get_by_role("columnheader", name="Лайки").get_by_role("button").click()
        expect(page.locator("tbody tr").first).to_contain_text("Лес зимой")
        self.click("Авторы")
        expect(page.locator("tbody tr")).to_have_count(3)
        page.locator(".author-row").filter(has_text="@another").click()
        expect(page.locator("tbody tr")).to_have_count(1)
        self.click("Аналитика")
        expect(page.locator(".summary")).to_contain_text("Повторные показы1")
        page.locator(".legend").filter(has_text="Халяль").click()
        expect(page.locator("tbody tr")).to_have_count(1)
        self.rate("Local", "yes")
        page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
        expect(page.locator("tbody tr")).to_have_count(2)
        self.click("Галерея")
        self.assertEqual(page.locator(".gallery .preview").count(), 2)
        add_video(self, "After")
        page.locator("aside nav button").first.click()
        self.click("Обновить")
        expect(cards).to_have_count(3)

    def test_publication_date_is_distinct_from_collection_in_all_views(self) -> None:
        from playwright.sync_api import expect

        # В Калифорнии точное время соответствует вечеру 29-го, календарная дата остаётся 30-м.
        for code, stamp in (("Local", "2025-12-30"), ("Timed", "2025-12-30T06:30:00Z")):
            sample = example("date-" + code, code).sample
            save_sample(self.db, "date-" + code, replace(sample, published_at=stamp))
        self.click("Обновить")
        page = self.page
        page.get_by_label("Сортировка").select_option("published")
        cards = page.locator(".gallery article")
        expect(cards.first).to_contain_text("Опубликовано 30 дек. 2025")
        expect(cards.first).to_contain_text("Причина · Подача")
        expect(cards.nth(1)).to_contain_text("Опубликовано 29 дек. 2025")
        expect(cards.last).to_contain_text("Нет даты публикации")
        cards.first.locator(".card-caption").click()
        dates = page.locator(".dates dd")
        expect(dates.first).to_have_text("30 дек. 2025")
        expect(dates.nth(1)).to_have_text("1 янв. 2026, 04:00")
        self.click("Закрыть")
        self.click("Таблица")
        expect(page.locator("tbody tr td:nth-last-child(2)")).to_have_text(
            ["30 дек. 2025", "29 дек. 2025", "—"]
        )
        self.click("Лента")
        page.keyboard.press("ArrowDown")
        expect(dates.first).to_have_text("29 дек. 2025, 22:30")
        page.keyboard.press("ArrowDown")
        expect(dates.first).to_have_text("—")

    def test_arrow_immediately_after_feed_scroll_uses_visible_reel(self) -> None:
        from playwright.sync_api import expect

        page = self.page
        self.click("Лента")
        page.locator(".stage").hover()
        header = page.locator(".player-head")
        expect(header).to_contain_text("1 / 2")
        # Нажимаем ↑ сразу после смены счётчика, до следующего кадра браузера.
        header.evaluate("""head => {
            const change = new MutationObserver(() => {
                if (!head.textContent.includes('2 / 2')) return;
                change.disconnect();
                head.dataset.sawSecond = "yes";
                window.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowUp'}));
            });
            change.observe(head, {subtree: true, childList: true, characterData: true});
        }""")
        page.mouse.wheel(0, 200)
        expect(header).to_have_attribute("data-saw-second", "yes")
        expect(header).to_contain_text("1 / 2")

    def test_hover_playback_details_keyboard_wheel_and_mobile(self) -> None:
        from playwright.sync_api import expect

        page = self.page
        page.locator(".preview").first.hover()
        page.wait_for_function(
            """() => {const v = document.querySelector('.preview video');
            return v && v.muted && v.currentTime>0}"""
        )
        page.locator(".preview").first.click()
        page.wait_for_function(
            """() => {const v = document.querySelector('.stage video');
            return v && Number.isFinite(v.duration) && v.currentTime>0}"""
        )
        video = page.locator(".stage video")
        video.focus()
        page.keyboard.press("Space")
        expect(video).to_have_js_property("paused", True)
        page.keyboard.press("Space")
        expect(video).to_have_js_property("paused", False)
        page.keyboard.press("m")
        expect(video).to_have_js_property("muted", True)
        expect(page.locator(".info .profile")).to_have_count(3)
        self.click("Замеры")
        expect(page.locator(".change")).to_have_text("+5")
        expect(page.locator(".trend")).to_be_visible()
        self.click("Расшифровка")
        expect(page.locator(".info-body")).to_contain_text("Расшифровки пока нет")
        page.keyboard.press("ArrowDown")
        expect(page.locator(".player-head")).to_contain_text("2 / 2")
        page.keyboard.press("Escape")
        self.click("Таблица")
        self.click("Лента")
        page.locator(".stage").hover()
        page.mouse.wheel(0, 200)
        expect(page.locator(".player-head")).to_contain_text("2 / 2")
        page.keyboard.press("ArrowUp")
        expect(page.locator(".player-head")).to_contain_text("1 / 2")
        self.click("Закрыть")
        expect(page.locator(".table-box")).to_be_visible()
        self.click("Галерея")
        page.set_viewport_size({"width": 390, "height": 844})
        self.click("Меню")
        page.locator(".mobile nav button").filter(has_text="Без оценки").click()
        expect(page.locator(".empty")).to_be_visible()
        self.click("Все Reels")
        expect(page.locator(".gallery article")).to_have_count(2)
        self.assertFalse(page.evaluate("document.body.scrollWidth > window.innerWidth"))
