"""Досмотр ролика без обращения к сети и без управления плеером."""

from __future__ import annotations

import os
import unittest
from dataclasses import replace
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

if TYPE_CHECKING:
    from reels.adapters.instagram.feed import Snapshot


@unittest.skipUnless(find_spec("playwright"), "нужна зависимость probe")
class PlaybackTests(unittest.TestCase):
    def setUp(self) -> None:
        from reels.adapters.instagram.feed import Snapshot
        from reels.application.probe import Card

        self.snap = Snapshot(
            Card(1, "Ab11", "", ("user",)),
            {
                "sourceId": "first",
                "duration": 8,
                "clock": 1,
                "playedTo": 1,
                "rate": 1,
                "ready": True,
            },
        )

    def state(self, **values: object) -> Snapshot:
        return replace(self.snap, data={**self.snap.data, **values})

    def watch(self, *states: Snapshot | str | Exception, seconds: float = 5) -> tuple[str, int]:
        from reels.adapters.instagram.playback import watch_tail

        # Единственное разрешённое действие помимо чтения карточки — ожидание.
        elapsed = 0.0

        def wait(milliseconds: float) -> None:
            nonlocal elapsed
            elapsed += milliseconds / 1000

        page = Mock(spec_set=["wait_for_timeout"])
        page.wait_for_timeout.side_effect = wait
        with (
            patch("reels.adapters.instagram.playback.read", side_effect=states),
            patch("reels.adapters.instagram.playback.monotonic", side_effect=lambda: elapsed),
        ):
            return watch_tail(page, self.snap, max_seconds=seconds)

    def test_deadline_and_end_are_distinct(self) -> None:
        self.assertEqual(self.watch(seconds=0), ("limit", 0))
        self.assertEqual(
            self.watch(self.snap, self.state(clock=1.25), self.state(clock=1.4), seconds=0.4),
            ("limit", 400),
        )
        self.assertEqual(self.watch(self.state(clock=7.8), self.state(clock=7.95)), ("end", 150))

    def test_loop_during_or_before_observation(self) -> None:
        self.assertEqual(self.watch(self.state(clock=0.3, playedTo=8)), ("end", 0))
        self.assertEqual(self.watch(self.state(clock=7.6), self.state(clock=0.1)), ("end", 250))

    def test_seek_in_the_middle_is_not_an_end(self) -> None:
        self.assertEqual(self.watch(self.state(clock=5), self.state(clock=3)), ("changed", 250))

    def test_no_wait_for_live_or_frozen_player(self) -> None:
        self.assertEqual(self.watch(self.state(duration=None)), ("unavailable", 0))
        self.assertEqual(self.watch(self.state(ready=False)), ("stalled", 0))
        self.assertEqual(self.watch(*([self.snap] * 5)), ("stalled", 1000))

    def test_player_publication_and_source_must_stay_the_same(self) -> None:
        for state in (
            "Не удалось выделить один плеер",
            self.state(sourceId="replacement"),
            replace(self.snap, card=replace(self.snap.card, element=2)),
            replace(self.snap, card=replace(self.snap.card, code="Other")),
        ):
            self.assertEqual(self.watch(self.snap, state), ("changed", 250))

    def test_manual_login_still_stops_the_session(self) -> None:
        from reels.adapters.instagram.browser import BrowserStopped

        with self.assertRaises(BrowserStopped):
            self.watch(self.snap, BrowserStopped("Ожидается ручной вход"))

    @unittest.skipUnless(
        os.getenv("REELS_BROWSER_TESTS") == "1" and find_spec("av") and find_spec("numpy"),
        "нужны тестовый Chromium и зависимости media",
    )
    def test_short_loop_keeps_the_played_range_in_offline_chromium(self) -> None:
        from base64 import b64encode

        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.browser import FEED
        from reels.adapters.instagram.feed import wait_card
        from reels.adapters.instagram.playback import watch_tail

        from .test_media_codecs import webm

        movie = "data:video/webm;base64," + b64encode(webm(audio=False)).decode()
        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        body = body.split("<script>")[0].replace(
            "<video autoplay", f'<video loop src="{movie}" autoplay'
        )
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(offline=True)
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
            page.goto(FEED)
            snap = wait_card(page)
            self.assertEqual(watch_tail(page, snap, max_seconds=2)[0], "end")
            page.wait_for_function(
                """() => {
                const v = document.querySelector('video');
                return v.played.end(0) >= v.duration - 0.01 && v.currentTime < 0.5;
            }""",
                timeout=5000,
            )
            self.assertEqual(watch_tail(page, snap, max_seconds=0.1)[0], "end")

    @unittest.skipUnless(os.getenv("REELS_BROWSER_TESTS") == "1", "нужен тестовый Chromium")
    def test_stream_replaced_on_the_same_element_in_offline_chromium(self) -> None:
        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.browser import FEED
        from reels.adapters.instagram.feed import wait_card
        from reels.adapters.instagram.playback import watch_tail

        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(offline=True)
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
            page.goto(FEED)
            snap = wait_card(page)
            self.assertEqual(watch_tail(page, snap, max_seconds=2)[0], "unavailable")
            page.evaluate("document.querySelector('video').srcObject = stream.clone()")
            after = wait_card(page)
            self.assertEqual(after.card, snap.card)
            self.assertNotEqual(after.data["sourceId"], snap.data["sourceId"])
            self.assertEqual(watch_tail(page, snap, max_seconds=2)[0], "changed")
