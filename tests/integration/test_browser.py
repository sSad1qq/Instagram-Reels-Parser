"""Явно включаемые проверки Chromium на вымышленной ленте с перехватом всех запросов."""

import os
import unittest
from pathlib import Path


@unittest.skipUnless(os.getenv("REELS_BROWSER_TESTS") == "1", "нужен тестовый Chromium")
class BrowserTests(unittest.TestCase):
    def test_offline_feed_and_profile_roundtrip_through_storage(self) -> None:
        from dataclasses import replace
        from tempfile import TemporaryDirectory

        from playwright.sync_api import Route, sync_playwright

        from reels.adapters.instagram.browser import FEED
        from reels.adapters.instagram.details import collect_details
        from reels.adapters.instagram.feed import capture, wait_card
        from reels.adapters.sqlite.database import open_database
        from reels.adapters.sqlite.storage import load_sample, save_sample

        feed = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        pages = {
            "p/Ab11/": '<a href="/p/Ab11/"><time datetime="2026-01-02T10:00:00Z">Jan 2</time></a>',
            "a.b/reels/": '<a href="/reel/Ab11/"><span><svg aria-label="View Count Icon" '
            'width="16" height="16"></svg>120K</span></a>',
        }

        def serve(route: Route) -> None:
            path = route.request.url.split("instagram.com/")[-1]
            body = (
                feed
                if route.request.url == FEED
                else (f'<a href="/direct/inbox/">Mail</a><main>{pages.get(path, "")}</main>')
            )
            route.fulfill(content_type="text/html; charset=utf-8", body=body)

        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(offline=True)
            page.route("**/*", serve)
            page.goto(FEED)
            sample, _ = capture(page, "offline", 1, wait_card(page))
            extra, _ = collect_details(page, sample)
        self.assertEqual(extra.post_time, "2026-01-02T10:00:00Z")
        self.assertTrue(extra.profile_views and extra.profile_views.value == 120_000)
        complete = replace(sample, details=extra)
        with TemporaryDirectory() as work:
            path = Path(work) / "offline.sqlite3"
            with open_database(path) as db:
                save_sample(db, "offline", sample)
                save_sample(db, "offline", complete)
            with open_database(path) as db:
                self.assertEqual(load_sample(db, "offline", 1), complete)

    def test_feed_in_offline_chromium(self) -> None:
        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.browser import FEED, BrowserStopped
        from reels.adapters.instagram.feed import (
            capture,
            next_card,
            publication_link,
            read,
            wait_card,
        )
        from reels.adapters.instagram.review import _page
        from reels.application.probe import FRAME_COUNT

        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(offline=True)
            page.route(
                "**/*",
                lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=body),
            )
            page.goto(FEED)
            snap = wait_card(page)
            self.assertEqual(snap.card.code, "Ab11")
            self.assertEqual(snap.card.authors, ("a.b", "co"))
            self.assertEqual(snap.card.caption, "Текст")
            self.assertEqual(snap.card.published_at, "2026-01-02")
            self.assertTrue(snap.card.likes and snap.card.likes.value == 14500)
            self.assertTrue(snap.card.comments and snap.card.comments.value == 0)
            self.assertTrue(snap.card.reposts and snap.card.reposts.value == 1507)
            self.assertTrue(snap.card.shares and snap.card.shares.value == 28000)
            sample, frames = capture(page, "offline", 1, snap)
            self.assertIsNotNone(sample.observation)
            self.assertTrue(sample.media and sample.media.different_frames)
            self.assertTrue(sample.media and sample.media.audio == "track")
            self.assertEqual(len(frames), FRAME_COUNT)
            self.assertTrue(all(jpg.startswith(b"\xff\xd8") for jpg in frames))
            review = browser.new_page(offline=True)
            review.set_content(_page(sample, frames, 2))
            self.assertEqual(review.locator("img").count(), FRAME_COUNT)
            self.assertTrue(
                review.evaluate("Array.from(document.images).every(i => i.naturalWidth)")
            )
            self.assertIn("14,5 тыс.", review.locator("aside").inner_text())
            self.assertIn("28K", review.locator("aside").inner_text())
            page.evaluate("""() => {
                document.querySelector('[aria-label="Share"]').closest('div')
                    .querySelector('span').remove();
            }""")
            hidden = read(page)
            assert not isinstance(hidden, str)
            self.assertIsNone(hidden.card.shares)
            self.assertEqual(hidden.card.reposts, snap.card.reposts)
            other = next_card(page, snap.card)
            self.assertEqual(other.card.code, "Next")
            self.assertFalse(capture(page, "offline", 2, snap)[1])
            with self.assertRaises(BrowserStopped):
                wait_card(page, other.card, timeout=0.25)
            page.evaluate("history.replaceState(null, '', '/reels/Another/')")
            conflict = read(page)
            assert not isinstance(conflict, str)
            self.assertTrue(conflict.card.conflict)
            self.assertIsNone(conflict.card.code)
            page.evaluate("document.querySelector('article:last-of-type').style.top='0'")
            self.assertIsInstance(read(page), str)
            page.evaluate("document.querySelector('article:last-of-type').remove()")
            # Как в реальной ленте, автор ведёт на вкладку Reels, а ссылка
            # публикации появляется только после загрузки меню.
            page.evaluate("""() => {
                document.querySelector("time").parentNode.remove();
                document.querySelector('a[href="/a.b/"]').href = "/a.b/reels/";
                document.querySelector("h1").outerHTML =
                    '<div role="presentation"><div role="button">' +
                    '<div dir="auto">Подпись</div></div></div>';
                const menu = document.createElement('button');
                menu.innerHTML = '<svg aria-label="More" width="20" height="20"></svg>';
                menu.onclick = () => {
                    const d = document.createElement('div');
                    d.role = 'dialog';
                    d.innerText = 'Меню';
                    document.body.appendChild(d);
                    setTimeout(() => {
                        d.innerHTML = '<a href="/reel/Another/">Go to post</a>';
                    }, 170);
                    document.addEventListener('keydown', e => {
                        if (e.key === 'Escape') d.remove();
                    }, {once: true});
                };
                document.querySelector('article').appendChild(menu);
            }""")
            real_layout = read(page)
            assert not isinstance(real_layout, str)
            self.assertEqual(real_layout.card.authors, ("a.b", "co"))
            self.assertEqual(real_layout.card.caption, "Подпись")
            self.assertEqual(
                publication_link(page, real_layout.card), "https://www.instagram.com/reel/Another/"
            )
            page.evaluate("history.replaceState(null, '', '/reels/AnotherCode/')")
            changed = read(page)
            assert not isinstance(changed, str)
            self.assertIsNone(publication_link(page, changed.card))
            page.evaluate("document.querySelector('article').innerHTML='<input type=password>'")
            with self.assertRaises(BrowserStopped):
                read(page)
            page.goto("https://www.instagram.com/challenge/")
            with self.assertRaises(BrowserStopped):
                read(page)

    def test_native_login_keeps_automation_out_of_sign_in(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.instagram.browser import LOGIN, chrome_login

        with (
            TemporaryDirectory() as tmp,
            patch("sys.platform", "darwin"),
            patch.object(Path, "is_file", return_value=True),
            patch("reels.adapters.instagram.browser.sync_playwright") as pw,
            patch("subprocess.run") as launch,
            patch("builtins.print"),
        ):
            profile = Path(tmp) / "chrome"
            launch.return_value.returncode = 0
            chrome_login(profile)
            pw.assert_not_called()
            launch.assert_called_once()
            args = launch.call_args.args[0]
            self.assertIn(f"--user-data-dir={profile}", args)
            self.assertEqual(args[-1], LOGIN)
            self.assertFalse(any("remote-debugging" in arg for arg in args))

    def test_native_chrome_preserves_mac_storage_settings(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.instagram.browser import chromium

        with (
            TemporaryDirectory() as tmp,
            patch("sys.platform", "darwin"),
            patch("reels.adapters.instagram.browser.sync_playwright") as pw,
        ):
            launch = pw.return_value.__enter__.return_value.chromium.launch_persistent_context
            with chromium(Path(tmp) / "chrome", chrome=True):
                pass
            self.assertEqual(launch.call_args.kwargs["channel"], "chrome")
            self.assertSetEqual(
                set(launch.call_args.kwargs["ignore_default_args"]),
                {"--use-mock-keychain", "--password-store=basic"},
            )
            with chromium(Path(tmp) / "chromium"):
                pass
            self.assertIsNone(launch.call_args.kwargs["ignore_default_args"])

    def test_partial_review_can_resume_without_skipping_other_rows(self) -> None:
        from contextlib import nullcontext
        from dataclasses import replace
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.synthetic import synthetic_observation
        from reels.application.probe import FRAME_COUNT, Sample
        from reels.runtime.probe import review
        from reels.runtime.report import Report

        with (
            TemporaryDirectory() as work,
            patch("reels.adapters.instagram.review.viewer", return_value=nullcontext()),
            patch("reels.adapters.instagram.review.review_sample") as choose,
        ):
            root = Path(work)
            report = Report.create(root)
            for position in (1, 2):
                obs = replace(
                    synthetic_observation(), position=position, session_id=report.folder.name
                )
                report.append(Sample(position, obs, None), [b"FRAME"] * FRAME_COUNT)
            report.status = "завершено"
            report.save()
            choose.side_effect = ("correct", None, "wrong")
            review(report)
            stored = Report.load(root, report.folder.name)
            self.assertEqual(stored.verdicts, {1: "correct"})
            self.assertTrue(report.private.exists())
            review(stored)
            self.assertEqual(stored.verdicts, {1: "correct", 2: "wrong"})
            self.assertFalse(report.private.exists())

    def test_extended_metrics_use_only_confirmed_permalink_and_view_icon(self) -> None:
        from dataclasses import replace
        from unittest.mock import patch

        from playwright.sync_api import Route, sync_playwright

        from reels.adapters.instagram import details
        from reels.adapters.instagram.browser import BrowserStopped
        from reels.adapters.instagram.review import _page
        from reels.adapters.synthetic import synthetic_observation
        from reels.application.probe import Sample

        obs = replace(
            synthetic_observation(),
            authors=("user.1", "user2"),
            reel_code="Ab_C",
            source_url="https://www.instagram.com/reel/Ab_C/",
            views=None,
        )
        row = Sample(1, obs, None)
        shell = '<a href="/direct/inbox/">Mail</a><main>'
        post = """
            <a href="/reel/Ab_C/c/3/"><time datetime="2026-01-03T19:50:00Z">comment</time></a>
            <time datetime="2026-01-03T19:50:00Z">unknown</time>
            <a href="/reel/ab_c/"><time datetime="2026-01-03T19:50:00Z">other</time></a>
            <a href="/p/Ab_C/?comment_id=1"><time datetime="2026-01-03T19:50:00Z">x</time></a>
            <a href="/user.1/reel/Ab_C/"><time datetime="2026-01-01T10:00:00Z">Jan 1</time></a>
        """
        grid = """
            <a href="/reel/Ab_C2/"><svg aria-label="View Count Icon" width="12" height="12"></svg>
            987K</a>
            <a href="https://wrong.invalid/reel/Ab_C/">99K</a>
        """
        tile = """<a href="/user2/reel/Ab_C/"><span>
            <svg aria-label="View Count Icon" width="16" height="16"></svg>12.5K</span></a>"""
        pages = {"p/Ab_C/": post, "user.1/reels/": grid, "user2/reels/": grid + tile}

        def serve(route: Route) -> None:
            path = route.request.url.split("instagram.com/")[-1]
            route.fulfill(
                content_type="text/html; charset=utf-8",
                body=shell + pages.get(path, "") + "</main>",
            )

        with (
            sync_playwright() as pw,
            pw.chromium.launch() as browser,
            patch.object(details, "MAX_SCROLLS", 0),
        ):
            page = browser.new_page(offline=True)
            page.route("**/*", serve)
            extra, clips = details.collect_details(page, row)
            self.assertEqual(extra.author_index, 1)
            self.assertEqual(extra.post_time, "2026-01-01T10:00:00Z")
            self.assertTrue(extra.profile_views and extra.profile_views.value == 12500)
            self.assertEqual(extra.pages, 3)
            self.assertEqual(set(clips), {"views", "date"})
            self.assertTrue(all(c.startswith(b"\xff\xd8") for c in clips.values()))
            view = browser.new_page(offline=True)
            view.set_content(_page(replace(row, details=extra), [clips["views"]] * 6, 1, clips))
            self.assertEqual(view.locator("section img").count(), 6)
            self.assertEqual(view.locator("figure img").count(), 2)
            self.assertIn("12.5K", view.locator("aside").inner_text())
            pages["p/Ab_C/"] = post + '<a href="/p/Ab_C/"><time datetime="2026-02-02">b</time></a>'
            pages["user2/reels/"] = grid
            missing, clips = details.collect_details(page, row)
            self.assertIsNone(missing.profile_views)
            self.assertIsNone(missing.post_time)
            self.assertEqual(clips, {})
            pages["user.1/reels/"] = '<input type="password">'
            with self.assertRaises(BrowserStopped):
                details.collect_details(page, row)
            with self.assertRaises(ValueError):
                details.collect_details(
                    page, replace(row, observation=replace(obs, reel_code="bad"))
                )

    def test_profile_requires_visible_unobstructed_counter(self) -> None:
        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram import details
        from reels.adapters.instagram.browser import BrowserStopped

        grid = """
            <a href="/direct/inbox/">Mail</a><main>
            <a href="/reel/Ab11/">
                <svg aria-label="View Count Icon" width="12" height="12"></svg>123
            </a></main>
            <div style="background:white; position:fixed; inset:0"></div>
        """
        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(offline=True)
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=grid))
            page.goto("https://www.instagram.com/test/reels/")
            self.assertEqual(details._read(page, "Ab11", "test")["wait"], "поле перекрыто")
            page.locator("div").evaluate("el=>el.remove()")
            self.assertEqual(details._read(page, "Ab11", "test")["value"], "123")
            page.locator("svg").evaluate("el=>el.ariaLabel='Like'")
            self.assertEqual(details._read(page, "Ab11", "test")["wait"], "нет значка просмотров")
            self.assertIn("scroll", details._read(page, "Ab12", "test"))
            page.evaluate("history.replaceState(null, '', '/other/reels/')")
            self.assertEqual(details._read(page, "Ab11", "test")["error"], "адрес изменился")
            page.evaluate("history.replaceState(null, '', '/challenge/')")
            with self.assertRaises(BrowserStopped):
                details._read(page, "Ab11", "test")

    def test_delayed_grid_and_http_limits(self) -> None:
        from time import monotonic

        from playwright.sync_api import Route, sync_playwright

        from reels.adapters.instagram import details
        from reels.adapters.instagram.browser import BrowserStopped

        grid = """
        <a href="/direct/inbox/">Mail</a>
        <main style="height:2000px"><a href="/reel/Wrong/">Wrong</a></main>
        <script>
        window.addEventListener("scroll",()=>setTimeout(()=>{
            document.querySelector("main").innerHTML=
            '<a href="/reel/Right/" style="position:absolute;top:1470px">'+
            '<svg aria-label="View Count Icon" width="15" height="15"></svg>1,733</a>';
        },240), {once:true});
        </script>"""
        status = 200

        def serve(route: Route) -> None:
            route.fulfill(status=status, content_type="text/html; charset=utf-8", body=grid)

        with sync_playwright() as pw, pw.chromium.launch() as browser:
            page = browser.new_page(offline=True)
            page.route("**/*", serve)
            found = details._lookup(page, "Right", "author", monotonic() + 5)
            self.assertEqual(found.value, "1,733")
            self.assertEqual(found.scrolls, 1)
            status = 404
            self.assertEqual(
                details._lookup(page, "Right", "author", monotonic() + 5).reason,
                "страница недоступна",
            )
            status = 429
            with self.assertRaises(BrowserStopped):
                details._lookup(page, "Right", "author", monotonic() + 5)
