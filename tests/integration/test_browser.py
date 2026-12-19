"""Явно включаемые проверки Chromium на вымышленной ленте с перехватом всех запросов."""

import os
import unittest
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from playwright.sync_api import Page

    from reels.adapters.instagram.feed import Snapshot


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
        from reels.adapters.sqlite.feedback import Feedback
        from reels.adapters.sqlite.outbox import Outbox
        from reels.adapters.sqlite.storage import load_sample, save_sample
        from reels.application.feedback import Request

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
            views, evidence = collect_details(page, sample, views_only=True)
            self.assertEqual(views.pages, 1)
            self.assertIsNone(views.post_checked_at)
            self.assertEqual(set(evidence), {"views"})
            self.assertEqual(views.author_index, 0)
            extra, _ = collect_details(page, sample)
        self.assertEqual(extra.post_time, "2026-01-02T10:00:00Z")
        self.assertTrue(extra.profile_views and extra.profile_views.value == 120_000)
        self.assertEqual(views.profile_views, extra.profile_views)
        complete = replace(sample, details=extra)
        with TemporaryDirectory() as work:
            path = Path(work) / "offline.sqlite3"
            with open_database(path) as db:
                save_sample(db, "offline", sample)
                save_sample(db, "offline", complete)
            with open_database(path) as db:
                self.assertEqual(load_sample(db, "offline", 1), complete)
                feedback = Feedback(db, 7)
                feedback.request_review(1)
                card = feedback.request(Request("reels"))
                digest = Outbox(db, 8).enqueue(1, "Тест")
                for text in (card.text, digest.text):
                    self.assertIn("Просмотры ≈ 120 000", text)
                    self.assertIn("Опубликовано 02.01.2026 10:00 UTC", text)

    def test_collection_saves_publication_day_without_inventing_a_time(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from playwright.sync_api import sync_playwright

        from reels.adapters.sqlite.database import open_database
        from reels.adapters.sqlite.storage import history
        from reels.runtime.collector import collect

        feed = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        feed = feed.replace('<time datetime="2026-01-02">date</time>', "Reel")
        feed += "<script>window.MediaRecorder = undefined;</script>"
        post = """
            <a href="/direct/inbox/">Mail</a><main>
            <a href="/p/Ab11/?comment_id=1"><time datetime="2026-04-04">comment</time></a>
            <a href="/p/Ab11/"><time datetime="2026-01-03">Jan 3</time></a></main>
        """
        profile = """
            <a href="/direct/inbox/">Mail</a><main>
            <a href="/reel/Ab11/"><span><svg aria-label="View Count Icon"
                width="16" height="16"></svg>120K</span></a></main>
        """
        with (
            TemporaryDirectory() as work,
            sync_playwright() as pw,
            pw.chromium.launch() as browser,
            patch("builtins.print"),
        ):
            ctx = browser.new_context(offline=True)
            ctx.route("**/reels/", lambda r: r.fulfill(content_type="text/html", body=feed))
            ctx.route("**/p/Ab11/", lambda r: r.fulfill(content_type="text/html", body=post))
            ctx.route("**/a.b/reels/", lambda r: r.fulfill(content_type="text/html", body=profile))
            with patch("reels.adapters.instagram.collector.chromium", return_value=ctx):
                collect(Path(work), 1)
            with open_database(Path(work) / "reels.sqlite3") as db:
                [sample] = history(db, "Ab11")
            self.assertIsNone(sample.published_at)
            self.assertEqual(sample.statistics.date_source, "post")
            self.assertEqual(sample.statistics.published_at, "2026-01-03")
            self.assertIsNotNone(sample.statistics.views)
            self.assertIsNone(sample.statistics.views_per_hour)

    def test_feed_date_requires_one_value_for_the_current_reel(self) -> None:
        from reels.adapters.instagram.feed import read

        page, _ = self._recording_page()
        page.evaluate("""() => {
            document.querySelector("article").insertAdjacentHTML("afterbegin", `
                <a href="https://invalid.test/reel/Ab11/"><time datetime="2026-01-04">X</time></a>
                <a href="/reel/Ab11/?comment_id=1"><time datetime="2026-01-05">X</time></a>
                <a href="/p/ab11/"><time datetime="2026-01-06">X</time></a>
                <a href="/p/Ab11/" style="opacity:0"><time datetime="2026-01-08">X</time></a>
            `);
        }""")
        snap = read(page)
        assert not isinstance(snap, str)
        self.assertEqual(snap.card.published_at, "2026-01-02")
        page.evaluate("""() => {
            document.querySelector("article").insertAdjacentHTML("afterbegin",
                '<a href="/p/Ab11/"><time datetime="2026-01-07">X</time></a>');
        }""")
        conflict = read(page)
        assert not isinstance(conflict, str)
        self.assertEqual(conflict.card.code, "Ab11")
        self.assertIsNone(conflict.card.published_at)
        page.evaluate("""document.querySelector('a[href="/reel/Ab11/"]').innerText = 'Reel'""")
        post = read(page)
        assert not isinstance(post, str)
        self.assertEqual(post.card.published_at, "2026-01-07")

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
            patch("os.access", return_value=True),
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
            self.assertEqual(
                args[0], "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
            )
            self.assertIn(f"--user-data-dir={profile}", args)
            self.assertEqual(args[-1], LOGIN)
            self.assertFalse(any("remote-debugging" in arg for arg in args))

    def test_mac_app_closes_only_its_login_process_on_exit(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.instagram import browser

        with (
            TemporaryDirectory() as tmp,
            patch("sys.platform", "darwin"),
            patch.dict(os.environ, REELS_MAC_APP="1"),
            patch.object(browser, "chrome_executable", return_value=browser._MAC_CHROME),
            patch("subprocess.Popen") as launch,
            patch("atexit.register", side_effect=lambda callback: callback) as register,
            patch("atexit.unregister") as unregister,
            patch("builtins.print"),
        ):
            profile = Path(tmp) / "chrome"
            child = launch.return_value.__enter__.return_value

            def close_app() -> int:
                register.assert_called_once_with(child.terminate)
                unregister.assert_not_called()
                register.call_args.args[0]()
                return -15

            child.wait.side_effect = close_app
            with self.assertRaises(browser.BrowserStopped):
                browser.chrome_login(profile)
            self.assertIn(f"--user-data-dir={profile}", launch.call_args.args[0])
            child.terminate.assert_called_once_with()
            unregister.assert_called_once_with(child.terminate)

    def test_native_chrome_preserves_mac_storage_settings(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.instagram.browser import chromium

        with (
            TemporaryDirectory() as tmp,
            patch("sys.platform", "darwin"),
            patch.object(Path, "is_file", return_value=True),
            patch("os.access", return_value=True),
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

    def test_native_mac_fallback_keeps_sign_in_separate_and_reuses_the_right_profile(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.instagram import browser

        with (
            TemporaryDirectory() as tmp,
            patch("sys.platform", "darwin"),
            patch.object(browser, "_MAC_CHROME", Path(tmp) / "Google Chrome") as chrome,
            patch.object(browser, "sync_playwright") as pw,
            patch("subprocess.run") as sign_in,
            patch("builtins.print"),
        ):
            profile = Path(tmp) / "Личные данные" / "chrome"
            profile.mkdir(parents=True)
            original = profile / "Local State"
            original.write_text("system")
            executable = Path(tmp) / "Браузер проекта"
            executable.touch(mode=0o700)
            driver = pw.return_value
            chromium = driver.__enter__.return_value.chromium
            chromium.executable_path = str(executable)
            launch = chromium.launch_persistent_context
            sign_in.return_value.returncode = 0

            def start_login(*args: object, **kwargs: object) -> object:
                driver.__exit__.assert_called_once()
                return sign_in.return_value

            sign_in.side_effect = start_login
            browser.chrome_login(profile)
            launch.assert_not_called()
            chromium.launch.assert_not_called()
            args = sign_in.call_args.args[0]
            self.assertEqual(args[0], str(executable))
            self.assertIn(f"--user-data-dir={profile / 'playwright'}", args)
            self.assertEqual(args[-1], browser.LOGIN)
            self.assertFalse(any("remote-debugging" in arg for arg in args))
            marker = profile / "playwright" / "Local State"
            marker.write_text("bundled")
            with browser.chromium(profile, chrome=True):
                pass
            self.assertEqual(launch.call_args.args[0], marker.parent)
            self.assertIsNone(launch.call_args.kwargs["channel"])
            self.assertEqual(launch.call_args.kwargs["executable_path"], executable)
            self.assertEqual(
                set(launch.call_args.kwargs["ignore_default_args"]),
                {"--use-mock-keychain", "--password-store=basic"},
            )
            chrome.touch(mode=0o700)
            with browser.chromium(profile, chrome=True):
                pass
            self.assertEqual(launch.call_args.args[0], profile)
            self.assertEqual(launch.call_args.kwargs["channel"], "chrome")
            self.assertIsNone(launch.call_args.kwargs["executable_path"])
            self.assertEqual(original.read_text(), "system")
            self.assertEqual(marker.read_text(), "bundled")

    def test_native_mac_fallback_missing_binary_cannot_start_login_or_collection(self) -> None:
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from reels.adapters.instagram import browser

        with (
            TemporaryDirectory() as tmp,
            patch("sys.platform", "darwin"),
            patch.object(browser, "_MAC_CHROME", Path(tmp) / "missing"),
            patch.object(browser, "sync_playwright") as pw,
            patch("subprocess.run") as sign_in,
        ):
            profile = Path(tmp) / "chrome"
            chromium = pw.return_value.__enter__.return_value.chromium
            chromium.executable_path = str(Path(tmp) / "missing-browser")
            with self.assertRaisesRegex(browser.BrowserStopped, "установку"):
                browser.chrome_login(profile)
            with self.assertRaisesRegex(browser.BrowserStopped, "установку"):
                with browser.chromium(profile, chrome=True):
                    self.fail("Окно без установленного браузера не должно открыться")
            self.assertFalse(profile.exists())
            sign_in.assert_not_called()
            chromium.launch_persistent_context.assert_not_called()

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
            for value in ("", "2026-02-31", "2026-02-01T10:00:00"):
                pages["p/Ab_C/"] = f'<a href="/p/Ab_C/"><time datetime="{value}">x</time></a>'
                invalid, _ = details.collect_details(page, row)
                self.assertIsNone(invalid.post_time)
                self.assertEqual(invalid.post_reason, "неизвестный формат даты публикации")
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

    def test_collection_writes_recording_and_stops_before_next_scroll(self) -> None:
        from base64 import b64encode
        from contextlib import redirect_stdout
        from io import StringIO
        from tempfile import TemporaryDirectory

        from playwright.sync_api import sync_playwright

        from reels.adapters.artifacts import verify_file
        from reels.adapters.instagram.collector import from_browser
        from reels.adapters.sqlite.collector import CollectorStore, artifacts
        from reels.adapters.sqlite.database import open_database
        from reels.adapters.sqlite.jobs import JobQueue
        from reels.application.collector import CollectionPaused, Limits
        from reels.runtime.collector import _consume

        fixture = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        fixture = fixture.replace(
            "const ctx = canvas", "canvas.width = 1440; canvas.height = 720; const ctx = canvas"
        )
        # Отдельный генератор звука в MediaStream, без вывода на колонки.
        body = fixture.replace(
            'document.querySelector("video").srcObject = stream;',
            """const osc = dest.context.createOscillator();
               osc.connect(dest); osc.start();
               dest.context.resume().then(() => {
                   document.querySelector("video").srcObject = stream;
               });""",
        )
        with (
            TemporaryDirectory() as work,
            open_database(Path(work) / "trial.db") as db,
            sync_playwright() as pw,
            pw.chromium.launch(args=["--autoplay-policy=no-user-gesture-required"]) as browser,
            browser.new_context(offline=True) as ctx,
            redirect_stdout(StringIO()) as output,
        ):
            ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
            store = CollectorStore(db, Path(work), Limits(queue=1))
            source = from_browser(ctx, "run", code=None, extended=False, seconds=2)
            with self.assertRaisesRegex(CollectionPaused, "очереди"):
                _consume(store, "run", source, 2, False)
            self.assertEqual(ctx.pages[0].evaluate("position"), 1)
            lease = JobQueue(db).claim("media", lease_seconds=60)
            assert lease
            key = lease.spec.inputs["capture"]
            items = artifacts(db, key)
            self.assertEqual([x.number for x in items], list(range(7)))
            self.assertEqual(db.execute("SELECT has_audio FROM captures").fetchone()[0], 1)
            video = verify_file(store.folder, key, items[0]).read_bytes()
            self.assertIn(b"V_VP8", video)
            self.assertIn(b"A_OPUS", video)
            self.assertGreater(len(video), 1000)
            # Читаемый заголовок WebM не гарантирует, что в конце остались видеокадры.
            playback = ctx.pages[0].evaluate(
                """data => new Promise(resolve => {
                    const clip = document.createElement('video');
                    clip.muted = true;
                    document.body.prepend(clip);
                    let last = 0;
                    const frame = (_, meta) => {
                        last = meta.mediaTime;
                        clip.requestVideoFrameCallback(frame);
                    };
                    clip.requestVideoFrameCallback(frame);
                    clip.onended = () => resolve({
                        size: [clip.videoWidth, clip.videoHeight], last, end: clip.currentTime
                    });
                    clip.onerror = () => resolve(null);
                    setTimeout(() => resolve(null), 8000);
                    clip.src = 'data:video/webm;base64,' + data;
                    clip.play().catch(() => resolve(null));
                })""",
                b64encode(video).decode(),
            )
            self.assertIsNotNone(playback)
            self.assertEqual(playback["size"], [960, 480])
            self.assertGreater(playback["last"], 1.3)
            self.assertLess(abs(playback["end"] - playback["last"]), 0.5)
            for item in items[1:]:
                self.assertTrue(verify_file(store.folder, key, item).is_file())
            self.assertNotIn("Ab11", output.getvalue())
            self.assertNotIn("a.b", output.getvalue())
            self.assertNotIn("instagram.com", output.getvalue())

    def _recording_page(self, *, autoplay: bool = False) -> tuple["Page", "Snapshot"]:
        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.browser import FEED
        from reels.adapters.instagram.feed import wait_card

        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        pw = self.enterContext(sync_playwright())
        args = ["--autoplay-policy=no-user-gesture-required"] if autoplay else []
        browser = self.enterContext(pw.chromium.launch(args=args))
        ctx = self.enterContext(browser.new_context(offline=True))
        ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
        page = ctx.new_page()
        page.goto(FEED)
        return page, wait_card(page)

    def test_platform_ai_badges_skip_both_sources_before_recording_or_preview(self) -> None:
        from unittest.mock import Mock, patch

        from reels.adapters.instagram.collector import from_browser, record, screen
        from reels.adapters.instagram.feed import read

        page, snap = self._recording_page(autoplay=True)
        page.evaluate("""() => {
            const article = document.querySelector('article');
            article.querySelector('h1').innerHTML = '<button>AI content</button>';
            article.insertAdjacentHTML('beforeend', '<button hidden>AI content</button>' +
                '<button style="opacity:0">AI-generated profile</button>' +
                '<button>Discussion of AI content</button>');
            article.insertAdjacentHTML('afterend', '<button>AI content</button>');
        }""")
        control = read(page)
        assert not isinstance(control, str)
        self.assertIsNone(control.card.ai_label)
        page.evaluate("""() => {
            const button = document.createElement('button');
            button.id = 'badge';
            button.innerHTML = '<span dir="auto"><span></span></span>';
            document.querySelector('article a').after(button);
        }""")
        preview = Mock()
        with (
            patch("reels.adapters.instagram.collector.open_page", return_value=page),
            patch("reels.adapters.instagram.collector.record") as record_mock,
            patch("reels.adapters.instagram.collector.collect_details") as details,
        ):
            for text, code, label in (
                ("AI content", None, "AI content"),
                ("AI‑generated profile", snap.card.code, "AI-generated profile"),
            ):
                page.evaluate("t => document.querySelector('#badge span span').innerText=t", text)
                marked = read(page)
                assert not isinstance(marked, str)
                reason = f"метка Instagram {label}"
                self.assertEqual(screen(page, marked, preview), reason)
                self.assertEqual(record(page, "manual", 1, marked, 30).sample.reason, reason)
                reel = next(
                    from_browser(
                        page.context, "test", code=code, extended=True, seconds=30, preview=preview
                    )
                )
                self.assertEqual(reel.sample.reason, reason)
                self.assertEqual(reel.files, ())
                self.assertIsNone(reel.sample.observation)
            preview.scene.assert_not_called()
            preview.speech.assert_not_called()
            record_mock.assert_not_called()
            details.assert_not_called()

    def test_english_screen_skips_without_full_capture_and_checks_again_after_speech(self) -> None:
        from unittest.mock import Mock, patch

        from reels.adapters.instagram.collector import from_browser, screen
        from reels.adapters.instagram.feed import wait_card

        page, snap = self._recording_page(autoplay=True)
        preview = Mock()
        preview.scene.return_value = False
        with (
            patch("reels.adapters.instagram.collector.open_page", return_value=page),
            patch("reels.adapters.instagram.collector.record") as record,
            patch("reels.adapters.instagram.collector.collect_details") as details,
        ):
            reel = next(
                from_browser(
                    page.context, "test", code=None, extended=True, seconds=30, preview=preview
                )
            )
            self.assertEqual(reel.sample.reason, "сцена не похожа на примеры")
            self.assertEqual(reel.files, ())
            repeat = next(
                from_browser(
                    page.context,
                    "repeat",
                    code=None,
                    extended=True,
                    seconds=30,
                    known=lambda code: True,
                    preview=preview,
                )
            )
            self.assertEqual(repeat.sample.reason, "ролик уже сохранён")
            preview.scene.assert_called_once()
            preview.speech.assert_not_called()
            record.assert_not_called()
            details.assert_not_called()
        page.evaluate("""async () => {
            const osc = dest.context.createOscillator();
            osc.connect(dest); osc.start();
            await dest.context.resume();
        }""")
        preview.scene.return_value = True
        preview.speech.return_value = "other"
        self.assertEqual(screen(page, snap, preview), "английская речь не подтверждена")
        preview.speech.assert_called_once()
        self.assertTrue(preview.speech.call_args.args[0].startswith(b"\x1aE\xdf\xa3"))

        def swipe(data: bytes) -> str:
            page.keyboard.press("ArrowDown")
            return "english"

        preview.speech.side_effect = swipe
        self.assertEqual(screen(page, snap, preview), "смена карточки при проверке речи")
        self.assertNotEqual(wait_card(page).card.code, snap.card.code)

    def test_preview_rechecks_only_uncertain_speech_and_leaves_no_files(self) -> None:
        from base64 import b64encode
        from unittest.mock import Mock, patch

        from reels.adapters.instagram.collector import screen
        from reels.adapters.instagram.feed import Snapshot
        from reels.application.probe import Card

        snap = Snapshot(Card(7, "New", "", ("user",)), {"clip": {}})
        page, preview = Mock(), Mock()
        handle = page.evaluate_handle.return_value
        data = {"data": b64encode(b"sample").decode(), "hasAudio": True}
        with patch("reels.adapters.instagram.collector.read", return_value=snap):
            for result, reason in (
                ("english", None),
                ("unclear", "английская речь не подтверждена"),
            ):
                preview.speech.side_effect = ("unclear", result)
                handle.evaluate.side_effect = (3, data, 6, data)
                self.assertEqual(screen(page, snap, preview), reason)
                self.assertEqual(
                    [call.args[1]["seconds"] for call in page.evaluate_handle.call_args_list],
                    [3, 6],
                )
                self.assertEqual(handle.dispose.call_count, 2)
                page.reset_mock()
            handle.evaluate.side_effect = (3, {"issue": "denied"})
            self.assertEqual(screen(page, snap, preview), "нет звука для проверки речи")
            handle.dispose.assert_called_once()

    def test_next_card_waits_for_scroll_already_in_progress(self) -> None:
        from unittest.mock import Mock, patch

        from reels.adapters.instagram.feed import next_card
        from reels.application.probe import Card

        page = Mock()
        previous = Card(7, "Old", "", ("user",))
        with (
            patch(
                "reels.adapters.instagram.feed.read", return_value="Не удалось выделить один плеер"
            ),
            patch("reels.adapters.instagram.feed.wait_card") as wait,
        ):
            self.assertIs(next_card(page, previous), wait.return_value)
            wait.assert_called_once_with(page, previous)
            page.keyboard.press.assert_not_called()

    def test_direct_example_does_not_depend_on_feed_preview(self) -> None:
        from unittest.mock import Mock, patch

        from reels.adapters.instagram.collector import from_browser

        page, snap = self._recording_page(autoplay=True)
        preview = Mock()
        with patch("reels.adapters.instagram.collector.open_page", return_value=page):
            reel = next(
                from_browser(
                    page.context,
                    "example",
                    code=snap.card.code,
                    extended=False,
                    seconds=2,
                    preview=preview,
                )
            )
        self.assertIsNotNone(reel.sample.observation)
        self.assertFalse(preview.mock_calls)

    def test_empty_webm_retries_all_frames_on_same_player(self) -> None:
        from base64 import b64encode

        from reels.adapters.instagram.collector import record

        page, snap = self._recording_page(autoplay=True)
        # Звуковая дорожка live, но до остановки первой записи данных нет.
        # Момент возобновления задаёт событие, а не скорость машины в CI.
        page.evaluate("""async () => {
            await dest.context.suspend();
            const osc = dest.context.createOscillator();
            osc.connect(dest); osc.start();
            window.attempts = [];
            window.MediaRecorder = class extends MediaRecorder {
                start(...args) {
                    if (this.stream.getVideoTracks().length) {
                        attempts.push(document.querySelector('video').currentTime);
                        if (attempts.length === 1) {
                            this.addEventListener("stop", () => dest.context.resume());
                        }
                    }
                    return super.start(...args);
                }
            };
        }""")
        shot = record(page, "retry", 1, snap, 2)
        starts = page.evaluate("attempts")
        self.assertEqual(len(starts), 2)
        self.assertEqual(shot.recording_issues, ("empty",))
        self.assertEqual([item.number for item in shot.files], list(range(7)))
        self.assertTrue(shot.has_audio)
        clip, *frames = shot.files
        self.assertIn(b"V_VP8", clip.data)
        self.assertIn(b"A_OPUS", clip.data)
        self.assertGreater(len(clip.data), 1000)
        # Проверяем сам сигнал генератора, одного заголовка Opus недостаточно.
        duration, signal = page.evaluate(
            """async data => {
                const bytes = Uint8Array.from(atob(data), c => c.charCodeAt(0));
                const audio = await dest.context.decodeAudioData(bytes.buffer);
                return [audio.duration, audio.getChannelData(0).some(x => Math.abs(x) > 0.01)];
            }""",
            b64encode(clip.data).decode(),
        )
        self.assertGreater(duration, 1.3)
        self.assertTrue(signal)
        self.assertGreater(clip.time_ms, starts[0] * 1000 + 1000)
        self.assertTrue(all(frame.time_ms >= clip.time_ms for frame in frames))
        self.assertEqual(page.evaluate("position"), 1)
        self.assertTrue(page.evaluate("stream.getTracks().every(t => t.readyState === 'live')"))

    def test_stalled_audio_keeps_video_and_reports_unavailable_sound(self) -> None:
        import json
        from contextlib import redirect_stdout
        from io import StringIO
        from tempfile import TemporaryDirectory

        from reels.adapters.artifacts import verify_file
        from reels.adapters.instagram.collector import record
        from reels.adapters.sqlite.collector import CollectorStore, artifacts
        from reels.adapters.sqlite.database import open_database
        from reels.application.collector import Limits
        from reels.runtime.collector import _consume

        work = self.enterContext(TemporaryDirectory())
        db = self.enterContext(open_database(Path(work) / "trial.db"))
        page, snap = self._recording_page()
        page.evaluate("() => dest.context.suspend()")
        shot = record(page, "silent", 1, snap, 2)
        store = CollectorStore(db, Path(work), Limits())
        with redirect_stdout(StringIO()) as output:
            _consume(store, "silent", iter([shot]), 1, False)
        report = json.loads(output.getvalue().splitlines()[-1])
        self.assertEqual(report["video_issues"], {"empty": 1, "audio_unavailable": 1})
        self.assertEqual(report["video_recovered"], 1)
        self.assertEqual(report["files_created"], 7)
        self.assertEqual(report["video_files"], 1)
        self.assertEqual(report["jobs_created"], 1)
        key, has_audio = db.execute("SELECT id,has_audio FROM captures").fetchone()
        self.assertEqual(has_audio, 0)
        clip = verify_file(store.folder, key, artifacts(db, key)[0]).read_bytes()
        self.assertIn(b"V_VP8", clip)
        self.assertNotIn(b"A_OPUS", clip)
        self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)

    def test_retry_rejects_replaced_source_and_limits_transient_failures(self) -> None:
        from unittest.mock import patch

        from reels.adapters.instagram.collector import record

        page, snap = self._recording_page()
        page.evaluate("""() => {
            window.starts = 0;
            window.MediaRecorder = class extends MediaRecorder {
                start(...args) {
                    if (this.stream.getVideoTracks().length) {
                        starts++;
                        throw new Error("личный текст");
                    }
                    return super.start(...args);
                }
            };
        }""")
        # Даже после двух сбоев остаётся один комплект JPEG, без третьей попытки.
        shot = record(page, "limit", 1, snap, 2)
        self.assertEqual(page.evaluate("starts"), 2)
        self.assertEqual(shot.recording_issues, ("setup", "setup"))
        self.assertEqual([item.number for item in shot.files], list(range(1, 7)))

        # Код и DOM-элемент остаются прежними, меняется только сам поток.
        def swap(_: object) -> "Snapshot":
            page.evaluate("document.querySelector('video').srcObject = stream.clone()")
            return snap

        with patch("reels.adapters.instagram.collector.read", side_effect=swap):
            changed = record(page, "source", 1, snap, 2)
        self.assertIsNone(changed.sample.observation)
        self.assertEqual(changed.files, ())
        self.assertEqual(page.evaluate("starts"), 3)

    def test_recording_denied_is_not_retried_or_logged_verbatim(self) -> None:
        from reels.adapters.instagram.collector import record

        page, snap = self._recording_page()
        page.evaluate("""() => {
            window.starts = 0;
            window.MediaRecorder = class extends MediaRecorder {
                start() {
                    starts++;
                    throw new DOMException("личный текст", "SecurityError");
                }
            };
        }""")
        shot = record(page, "denied", 1, snap, 2)
        self.assertEqual(page.evaluate("starts"), 1)
        self.assertEqual(shot.recording_issues, ("denied",))
        self.assertEqual([item.number for item in shot.files], list(range(1, 7)))

    def test_collection_discards_changed_card_and_wrong_link(self) -> None:
        from unittest.mock import patch

        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.browser import FEED
        from reels.adapters.instagram.collector import from_browser, record
        from reels.adapters.instagram.feed import wait_card

        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        with (
            sync_playwright() as pw,
            pw.chromium.launch() as browser,
            browser.new_context(offline=True) as ctx,
        ):
            ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
            page = ctx.new_page()
            page.goto(FEED)
            snap = wait_card(page)
            page.evaluate(
                "setTimeout(()=>document.querySelector('time').parentNode.href='/reel/Other/', 500)"
            )
            bad = record(page, "test", 1, snap, 2)
            self.assertIsNone(bad.sample.observation)
            self.assertTrue(bad.sample.reason)
            self.assertEqual(bad.files, ())
            wrong = list(from_browser(ctx, "wrong", code="Other", extended=False, seconds=2))
            self.assertEqual(len(wrong), 1)
            self.assertIsNone(wrong[0].sample.observation)
            self.assertEqual(wrong[0].files, ())
            self.assertEqual(page.url, FEED + "Other/")
            with patch("reels.adapters.instagram.collector.record") as recorder:
                single = list(
                    from_browser(
                        ctx,
                        "link",
                        code="Ab11",
                        extended=False,
                        seconds=2,
                        known=lambda code: code == "Ab11",
                    )
                )
                recorder.assert_not_called()
            self.assertEqual(len(single), 1)
            obs = single[0].sample.observation
            self.assertTrue(obs and obs.reel_code == "Ab11")

    def test_collector_login_pause_requires_verified_resume_and_respects_trial(self) -> None:
        import json
        from collections.abc import Callable
        from contextlib import redirect_stdout
        from io import StringIO
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.browser import BrowserStopped
        from reels.adapters.instagram.collector import from_browser
        from reels.adapters.sqlite.database import open_database
        from reels.application.collector import CollectionPaused, Preview
        from reels.runtime.collector import _exclusive, collect
        from reels.runtime.paths import trial_directory

        body = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        with (
            TemporaryDirectory() as work,
            sync_playwright() as pw,
            pw.chromium.launch() as browser,
            browser.new_context(offline=True) as ctx,
            redirect_stdout(StringIO()) as log,
        ):
            root = Path(work)
            for name in ("..", ".", "../data", "/tmp", "a/b"):
                with self.assertRaises(ValueError):
                    trial_directory(root, name)
            with _exclusive(root), self.assertRaises(CollectionPaused):
                collect(root, 1, trial="retry")
            login = True
            # После входа плеер доступен, но запись WebM браузером не поддерживается.
            body += "<script>window.MediaRecorder = undefined;</script>"
            ctx.route(
                "**/*",
                lambda route: route.fulfill(
                    content_type="text/html",
                    body="<input type=password>" if login else body,
                ),
            )

            def browser_source(
                folder: Path,
                session: str,
                *,
                chrome: bool,
                code: str | None,
                extended: bool,
                seconds: int,
                known: Callable[[str], bool],
                preview: Preview | None,
            ) -> object:
                self.assertIsNone(preview)
                return from_browser(
                    ctx,
                    session,
                    code=code,
                    extended=extended,
                    seconds=seconds,
                    known=known,
                    preview=preview,
                )

            with patch("reels.runtime.collector.instagram", side_effect=browser_source):
                with self.assertRaises(BrowserStopped):
                    collect(root, 1, trial="retry", extended=False)
                login = False
                with self.assertRaises(CollectionPaused):
                    collect(root, 1, trial="retry", extended=False)
                self.assertTrue(ctx.pages[0].locator("input").count())
                collect(root, 1, trial="retry", extended=False, resume=True)
            self.assertFalse((root / "reels.sqlite3").exists())
            with open_database(root / "trials" / "retry" / "reels.sqlite3") as db:
                self.assertEqual(
                    db.execute("SELECT count(*) FROM collector_pause").fetchone()[0], 0
                )
                self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 1)
            result = json.loads(log.getvalue().splitlines()[-1])
            self.assertEqual(result["shows"], 1)
            self.assertEqual(result["jobs_created"], 1)
            self.assertEqual(result["video_files"], 0)
            self.assertEqual(result["video_issues"], {"unsupported": 1})
            self.assertEqual(result["video_recovered"], 0)
            self.assertEqual(result["files_created"], 6)

    def test_owner_pause_before_scroll_can_resume_same_batch(self) -> None:
        from collections.abc import Iterator
        from contextlib import redirect_stdout
        from io import StringIO
        from tempfile import TemporaryDirectory
        from unittest.mock import patch

        from playwright.sync_api import sync_playwright

        from reels.adapters.instagram.collector import from_browser
        from reels.adapters.sqlite.collector import CollectorStore
        from reels.adapters.sqlite.control import local_command, process_update
        from reels.adapters.sqlite.database import open_database
        from reels.application.collector import Capture, Limits
        from reels.runtime.collector import _consume

        fixture = (Path(__file__).parents[1] / "fixtures" / "feed.html").read_text()
        body = fixture + "<script>window.MediaRecorder = undefined;</script>"
        with (
            TemporaryDirectory() as work,
            open_database(Path(work) / "trial.db") as db,
            open_database(Path(work) / "trial.db") as owner,
            sync_playwright() as pw,
            pw.chromium.launch() as browser,
            browser.new_context(offline=True) as ctx,
            redirect_stdout(StringIO()) as log,
        ):
            ctx.route("**/*", lambda route: route.fulfill(content_type="text/html", body=body))
            store = CollectorStore(db, Path(work), Limits())

            def source() -> Iterator[Capture]:
                cards = from_browser(ctx, "run", code=None, extended=False, seconds=2)
                first = next(cards)
                process_update(owner, 1, 21, "pause")
                yield first
                yield next(cards)

            def waiting(seconds: float) -> None:
                self.assertEqual(ctx.pages[0].evaluate("position"), 1)
                self.assertFalse(db.in_transaction)
                status = local_command(owner, "status")
                self.assertFalse(status.enabled)
                self.assertEqual((status.shows, status.jobs), (1, {"pending": 1}))
                process_update(owner, 1, 22, "resume")

            with patch("reels.runtime.collector.sleep", side_effect=waiting) as wait:
                _consume(store, "run", source(), 2, False)
            wait.assert_called_once()
            self.assertEqual(ctx.pages[0].evaluate("position"), 2)
            self.assertEqual(store.backlog(), 2)
            self.assertIn("Ожидаю /resume", log.getvalue())
            browser.close()
            self.assertEqual(local_command(owner, "status").shows, 2)
