"""Каталог читает независимый снимок SQLite. Никаких обращений к Instagram и Telegram."""

import sqlite3
import unittest
from dataclasses import replace
from datetime import timedelta
from importlib.util import find_spec
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock, patch

from reels.adapters.sqlite.control import process_reason
from reels.adapters.sqlite.database import read_connection
from reels.adapters.sqlite.storage import save_sample
from reels.application.collector import MediaFile
from reels.application.probe import Sample
from reels.domain.observation import Metric
from reels.runtime.judge import run_judge
from reels.runtime.media import run_jobs

from .test_collector import example
from .test_judge import SPEECH, answer
from .test_media_codecs import jpeg, webm
from .test_preferences import PreferenceFixture

AVAILABLE = all(find_spec(x) for x in ("av", "PIL", "fastapi", "httpx", "uvicorn"))
CODE = "Test_1"


def add_video(fixture: PreferenceFixture, name: str = CODE) -> Path:
    raw = example(name, name)
    frames = tuple(MediaFile(i, 100 * i, jpeg("navy")) for i in range(1, 7))
    clip = MediaFile(0, 0, webm(audio=True))
    fixture.store.save(name, replace(raw, files=(clip, *frames)))
    key = fixture.db.execute("SELECT id FROM captures WHERE reel_code=?", (name,)).fetchone()[0]
    return fixture.store.folder / str(key) / "video.webm"


@unittest.skipUnless(AVAILABLE, "Установите extra viewer и dev")
class ViewerTests(PreferenceFixture):
    def setUp(self) -> None:
        super().setUp()
        from fastapi.testclient import TestClient

        from reels.runtime.viewer import create_app

        self.client = self.enterContext(
            TestClient(create_app(self.data, "test"), base_url="http://127.0.0.1:8765")
        )

    def test_latest_known_metrics_and_authors_on_unique_publications(self) -> None:
        self.add("Case", caption="Первая подпись")
        self.add("case")
        self.feedback.add("OnlyLink", "example")
        obs = example("later", "Case").sample.observation
        assert obs
        later = replace(
            obs,
            authors=("third", "demo_author"),
            views=None,
            likes=Metric(raw="0", value=0),
            comments=Metric(raw="4", value=4),
            observed_at=obs.observed_at + timedelta(days=1),
        )
        save_sample(self.db, "later", Sample(1, later, None, published_at="2026-01-01T10:00:00Z"))
        save_sample(self.db, "later", Sample(2, None, "Смена плеера"))
        response = self.client.get("/api/catalog")
        info = response.json()
        self.assertEqual(len(info["items"]), 2)
        self.assertEqual(info["skipped"], 1)
        self.assertEqual(info["sessions"], 3)
        card = info["items"][0]
        self.assertEqual(card["code"], "Case")
        self.assertEqual(card["authors"], ["third", "demo_author", "demo_coauthor"])
        self.assertEqual(card["shows"], 2)
        self.assertEqual(card["caption"], "Первая подпись")
        self.assertEqual(card["published"], "2026-01-01T10:00:00Z")
        metrics = card["metrics"]
        self.assertEqual(metrics["likes"]["value"], 0)
        self.assertEqual(metrics["comments"]["value"], 4)
        self.assertEqual(metrics["views"]["value"], 12500)
        self.assertTrue(metrics["views"]["rounded"])
        self.assertNotIn("shares", metrics)
        history = self.client.get("/api/reels/Case").json()["history"]
        self.assertEqual([x["value"] for x in history if x["field"] == "comments"], [0, 4])
        self.assertEqual(self.client.get("/api/reels/OnlyLink").status_code, 404)

    def test_publication_time_is_independent_of_collection_and_latest_show(self) -> None:
        self.add("Main")
        self.add("main")
        self.db.execute("UPDATE shows SET published_at='вчера'")
        self.db.execute(
            """INSERT INTO detail_checks
               (show_id, post_time, post_checked_at, pages, scrolls, elapsed_ms)
               VALUES (1, '2025-12-31T11:35:00Z', '2026-01-01T12:01:00Z', 1, 0, 100)"""
        )
        later = example("repeat", "Main").sample
        save_sample(self.db, "repeat", replace(later, published_at="2025-12-31"))
        items = self.client.get("/api/catalog").json()["items"]
        cards = {item["code"]: item for item in items}
        self.assertEqual(cards["Main"]["published"], "2025-12-31T11:35:00Z")
        self.assertNotEqual(cards["Main"]["published"], cards["Main"]["collected"])
        self.assertIsNone(cards["main"]["published"])

    def test_read_only_and_refresh_after_feedback(self) -> None:
        with read_connection(self.path) as db, self.assertRaises(sqlite3.OperationalError):
            db.execute("DELETE FROM publications")
        self.add("Scene")
        self.rate("Scene", "no", "plot")
        before = self.path.read_bytes()
        first = self.client.get("/api/catalog")
        card = first.json()["items"][0]
        self.assertEqual((card["rating"], card["reason"]), ("no", "Сюжет"))
        self.assertNotIn("recipient_id", first.text)
        self.assertNotIn("capture_id", first.text)
        headers = {"If-None-Match": first.headers["etag"]}
        self.assertEqual(self.client.get("/api/catalog", headers=headers).status_code, 304)
        self.assertEqual(self.path.read_bytes(), before)
        self.rate("Scene", "yes")
        second = self.client.get("/api/catalog", headers=headers)
        self.assertEqual(second.status_code, 200)
        card = second.json()["items"][0]
        self.assertEqual((card["rating"], card["reason"]), ("yes", None))

    def test_text_reason_and_multiple_recipients_are_separate(self) -> None:
        from fastapi.testclient import TestClient

        from reels.runtime.viewer import create_app

        self.add("Scene")
        self.rate("Scene", "no")
        card = self.feedback.card("Scene")
        self.feedback.bind(card, 23, 100)
        self.feedback.bind_prompt(card, 23, 200)
        self.update += 1
        process_reason(self.db, 23, self.update, self.owner, 200, "Личная причина")
        self.assertIn("Личная причина", self.client.get("/api/catalog").text)
        self.rate("Scene", "unsure", owner=12)
        self.assertEqual(self.client.get("/api/catalog").status_code, 503)
        with self.assertRaisesRegex(ValueError, "recipient"):
            create_app(self.data, "test")
        with TestClient(create_app(self.data, "test", 12), base_url="http://localhost") as client:
            response = client.get("/api/catalog")
            self.assertNotIn("Личная причина", response.text)
            self.assertEqual(response.json()["items"][0]["rating"], "unsure")

    def test_transcript_and_judgment_survive_cleanup(self) -> None:
        self.add("Good", caption="Пример")
        self.add("Bad", 1)
        key = self.add("New")
        self.rate("Good", "yes")
        self.rate("Bad", "no", "style")
        self.select()
        run_jobs(self.queue, self.store.folder, "speech", 10, speech=lambda clip: SPEECH)
        judge = Mock()
        judge.evaluate.return_value = answer()
        run_judge(
            self.queue,
            self.owner,
            self.store.folder,
            judge,
            limit=1,
            resume=False,
            retry=False,
            show=None,
            model="test",
        )
        self.db.execute(
            "UPDATE media_features SET files_state='deleted' WHERE capture_id=?", (key,)
        )
        response = self.client.get("/api/reels/New").json()
        self.assertEqual(response["segments"][0]["text"], SPEECH.segments[0].text)
        self.assertEqual(response["judgment"]["decision"], "подходит")
        self.assertEqual(response["judgment"]["frames"][0]["number"], 1)
        self.assertEqual(self.client.get("/api/media/New/3").status_code, 404)
        item = next(
            it for it in self.client.get("/api/catalog").json()["items"] if it["code"] == "New"
        )
        self.assertFalse(item["video"])
        self.assertIsNone(item["poster"])

    @unittest.skipUnless(find_spec("numpy"), "Для создания WebM нужен extra media")
    def test_audio_thumbnail_range_and_removed_file(self) -> None:
        import av

        path = add_video(self)
        original = path.read_bytes()
        url = f"/api/media/{CODE}/0"
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "video/webm")
        with av.open(BytesIO(response.content), mode="r") as clip:
            self.assertTrue(clip.duration)
            self.assertEqual(len(clip.streams.audio), 1)
            self.assertIsNotNone(next(clip.decode(video=0)))
        self.assertEqual(
            self.client.head(url).headers["content-length"], str(len(response.content))
        )
        for header, expected in [
            ("2-9", response.content[2:10]),
            ("-8", response.content[-8:]),
            ("8-", response.content[8:]),
        ]:
            chunk = self.client.get(url, headers={"Range": "bytes=" + header})
            self.assertEqual(chunk.status_code, 206)
            self.assertEqual(chunk.content, expected)
        self.assertEqual(
            self.client.get(url, headers={"Range": "bytes=99999999-"}).status_code, 416
        )
        self.assertEqual(self.client.get(url + "?mp4=true").content[4:8], b"ftyp")
        self.assertTrue(self.client.get(url + "?poster=true").content.startswith(b"\xff\xd8"))
        self.assertEqual(path.read_bytes(), original)
        path.write_bytes(b"x" * len(original))
        self.assertEqual(self.client.get(url).status_code, 404)
        path.unlink()
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(f"/api/media/{CODE}/3").status_code, 200)
        self.assertFalse(self.client.get("/api/catalog").json()["items"][0]["video"])

    def test_only_local_read_requests_and_registered_files(self) -> None:
        key = self.add("Scene")
        url = "/api/catalog"
        response = self.client.get(url)
        self.assertEqual(response.headers["cache-control"], "no-store")
        self.assertEqual(self.client.post(url).status_code, 405)
        for headers in (
            {"Host": "example.org"},
            {"Origin": "https://example.org"},
            {"Sec-Fetch-Site": "cross-site"},
        ):
            self.assertEqual(self.client.get(url, headers=headers).status_code, 403)
        for path in (
            "/telegram.json",
            "/reels.sqlite3",
            "/artifacts",
            "/docs",
            "/api/media/Scene/7",
        ):
            self.assertEqual(self.client.get(path).status_code, 404)
        frame = self.store.folder / key / "3.jpg"
        frame.unlink()
        frame.symlink_to(self.path)
        self.assertEqual(self.client.get("/api/media/Scene/3").status_code, 404)
        with patch("reels.runtime.viewer.playable", side_effect=AssertionError):
            self.db.execute("UPDATE media_features SET files_state='deleting'")
            self.assertEqual(self.client.get("/api/media/Scene/0").status_code, 404)
