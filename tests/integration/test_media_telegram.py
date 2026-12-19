"""Личный чат и подборка используют одну видеокарточку. Сеть не нужна."""

import json
import unittest
from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from email import policy
from email.parser import BytesParser
from importlib.util import find_spec
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.telegram.api import Telegram, TemporaryError
from reels.application.collector import Limits, MediaFile
from reels.application.feedback import Card
from reels.application.text import units
from reels.runtime.bot import Settings, poll
from reels.runtime.cards import video_caption, video_for_card
from reels.runtime.sender import send_card

from .test_bot import NAME, OWNER, TOKEN, message
from .test_collector import example
from .test_feedback import BOT, CODE, LINK, click
from .test_media_codecs import webm

_HAS_AV = find_spec("av") is not None and find_spec("numpy") is not None


class VideoTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.enterContext(open_database(self.home / "reels.sqlite3"))
        self.store = CollectorStore(self.db, self.home, Limits())
        self.settings = Settings(TOKEN, OWNER, None)
        self.api = Telegram(TOKEN)
        self.box = Outbox(self.db, OWNER)
        self.feedback = Feedback(self.db, OWNER)
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Доступ к сети")))
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.errors = self.enterContext(redirect_stderr(StringIO()))

    def capture(self, recording: bytes | None, *, audio: bool = True, code: str = CODE) -> Path:
        raw = example(code, code)
        clip = (MediaFile(0, 0, recording),) if recording else ()
        self.store.save(
            code,
            replace(raw, files=(*clip, *raw.files[1:]), has_audio=audio if recording else None),
        )
        key = str(
            self.db.execute("SELECT id FROM captures WHERE reel_code = ?", (code,)).fetchone()[0]
        )
        return self.store.folder / key / "video.webm"

    def test_multipart_video_has_caption_keyboard_and_unmodified_binary(self) -> None:
        text = "Тест · demo\n" + "🧡" * 800 + "\n\nПочему выбран\nЕсть шутка в финале"
        caption = video_caption(text)
        self.assertLessEqual(units(caption), 1024)
        self.assertIn("Есть шутка в финале", caption)
        self.assertTrue(caption.startswith("Тест · demo"))
        video = b"\x00\xff\x01\r\n--reels-a\x00"
        card = Card("0" * 20, CODE)
        with patch("reels.adapters.telegram.api.HTTPSConnection") as https:
            conn = https.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200
            result = {"message_id": 41, "chat": {"id": OWNER, "type": "private"}}
            response.read.return_value = json.dumps({"ok": True, "result": result}).encode()
            self.assertEqual(self.api.send_video(OWNER, caption, card, video), 41)
            method, url, body, headers = conn.request.call_args.args
            self.assertEqual((method, url), ("POST", f"/bot{TOKEN}/sendVideo"))
            self.assertNotIn(TOKEN.encode(), body)
            mime = f"Content-Type: {headers['Content-Type']}\r\nMIME-Version: 1.0\r\n\r\n".encode()
            parsed = BytesParser(policy=policy.default).parsebytes(mime + body)
            fields: dict[Any, Any] = {
                part.get_param("name", header="content-disposition"): part
                for part in parsed.walk()
                if not part.is_multipart()
            }
            self.assertEqual(fields["video"].get_payload(decode=True), video)
            self.assertEqual(fields["video"].get_content_type(), "video/mp4")
            self.assertEqual(fields["video"].get_filename(), "reel.mp4")
            self.assertEqual(fields["caption"].get_payload(decode=True).decode(), caption)
            self.assertEqual(fields["chat_id"].get_payload(), str(OWNER))
            self.assertEqual(fields["supports_streaming"].get_payload(), "true")
            markup = json.loads(fields["reply_markup"].get_payload(decode=True))
            self.assertEqual(markup["inline_keyboard"][0][0]["url"], LINK)
            self.assertEqual(markup["inline_keyboard"][1][1]["text"], "Харам")

    @unittest.skipUnless(_HAS_AV, "Установите extra media")
    def test_review_uploads_mp4_and_accepts_click_on_this_video(self) -> None:
        import av

        original = webm(audio=True)
        path = self.capture(original)
        self.feedback.request_review(1)
        receipt = {"message_id": 401, "chat": {"type": "private", "id": OWNER}}
        with patch.object(
            Telegram, "_post", side_effect=[[message(1, "/review reels")], receipt]
        ) as post:
            poll(self.db, self.api, self.settings, BOT, NAME, self.home)
        self.assertEqual([c.args[0] for c in post.call_args_list], ["getUpdates", "sendVideo"])
        body = post.call_args.args[1]
        self.assertEqual(body["chat_id"], OWNER)
        self.assertTrue(body["supports_streaming"])
        self.assertIn("Фрагмент", body["caption"])
        self.assertIn("Просмотры ≈ 12 500", body["caption"])
        data = body["video"]
        self.assertLess(data.index(b"moov"), data.index(b"mdat"))
        with av.open(BytesIO(data), mode="r") as video:
            self.assertEqual(video.streams.video[0].codec_context.name, "h264")
            self.assertEqual(video.streams.audio[0].codec_context.name, "aac")
            frames = list(video.decode())
            self.assertEqual(sum(isinstance(f, av.VideoFrame) for f in frames), 10)
            self.assertTrue(any(isinstance(f, av.AudioFrame) for f in frames))
        self.assertEqual(path.read_bytes(), original)
        rows = body["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[0][0]["url"], LINK)
        miss = click(2, rows[1][1]["callback_data"], video={"file_id": "ignored"})
        with patch.object(Telegram, "_post", side_effect=[[miss], True, receipt]) as post:
            poll(self.db, self.api, self.settings, BOT, NAME, self.home)
        self.assertEqual(post.call_args.args[0], "editMessageReplyMarkup")
        self.assertEqual(post.call_args.args[1]["message_id"], 401)
        self.assertEqual(self.db.execute("SELECT rating FROM current_feedback").fetchone()[0], "no")
        self.assertFalse(self.db.execute("SELECT 1 FROM deliveries").fetchone())

    @unittest.skipUnless(_HAS_AV, "Установите extra media")
    def test_review_continues_with_next_video_then_link_without_another_command(self) -> None:
        self.capture(webm(audio=True))
        self.capture(webm(audio=False), audio=False, code="Next")
        self.capture(None, code="Last")
        self.db.execute("UPDATE shows SET published_at='2025-12-30' WHERE id=2")
        self.db.execute("UPDATE shows SET published_at='2025-12-31T12:00:00Z' WHERE id=3")
        for show_id in (1, 2, 3):
            self.feedback.request_review(show_id)

        def step(event: dict[str, Any], mid: int, method: str) -> dict[str, Any]:
            receipt = {"message_id": mid, "chat": {"type": "private", "id": OWNER}}
            replies = (
                [[event], receipt]
                if mid == 401
                else [[event], True, {**receipt, "message_id": mid - 1}, receipt]
            )
            with patch.object(Telegram, "_post", side_effect=replies) as post:
                poll(self.db, self.api, self.settings, BOT, NAME, self.home)
            self.assertEqual(post.call_args.args[0], method)
            self.assertEqual(post.call_count, len(replies))
            body: dict[str, Any] = post.call_args.args[1]
            return body

        first = step(message(1, "/review reels"), 401, "sendVideo")
        self.assertIn("Дата публикации неизвестна", first["caption"])
        yes = first["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        second = step(click(2, yes), 402, "sendVideo")
        self.assertIn("Next", second["caption"])
        self.assertIn("Опубликовано 30.12.2025\n", second["caption"])
        self.assertIn("Просмотры ≈ 12 500", second["caption"])
        self.assertNotEqual(first["video"], second["video"])
        yes = second["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        last = step(click(3, yes, 402), 403, "sendMessage")
        self.assertIn("Опубликовано 31.12.2025 12:00 UTC", last["text"])
        self.assertIn("Просмотры ≈ 12 500", last["text"])
        self.assertIn("Last", last["reply_markup"]["inline_keyboard"][0][0]["url"])
        self.assertNotIn("video", last)
        self.assertEqual(
            self.db.execute(
                "SELECT message_id FROM active_reviews JOIN feedback_messages USING(button_key)"
            ).fetchone()[0],
            403,
        )

    @unittest.skipUnless(_HAS_AV, "Установите extra media")
    def test_browser_audio_jitter_keeps_start_and_length_without_backwards_timestamps(self) -> None:
        import av

        source = self.capture(webm(audio=True, jitter=True))
        with av.open(source, mode="r") as clip:
            original = [float(frame.time or 0) for frame in clip.decode(audio=0)]
        self.assertAlmostEqual(original[3] - original[2], 0.037, places=3)
        movie = video_for_card(self.db, self.store.folder, CODE)
        assert movie
        with av.open(BytesIO(movie), mode="r") as clip:
            times = [float(frame.time or 0) for frame in clip.decode(audio=0)]
        self.assertAlmostEqual(times[0], original[0], delta=0.025)
        self.assertAlmostEqual(times[-1] - times[0], 1, delta=0.025)
        for i in range(1, len(times)):
            self.assertAlmostEqual(times[i] - times[i - 1], 1024 / 48000, places=4)

    @unittest.skipUnless(_HAS_AV, "Установите extra media")
    def test_outbox_video_without_sound_and_no_repeat_after_verified_receipt(self) -> None:
        import av

        self.capture(webm(audio=False), audio=False)
        self.box.enqueue(1, "В конце есть развязка")

        def upload(method: str, data: dict[str, Any], timeout: int) -> object:
            self.assertEqual(method, "sendVideo")
            self.assertFalse(self.db.in_transaction)
            self.assertEqual(self.box.get(1).state, "sending")
            self.assertIn("В конце есть развязка", data["caption"])
            with av.open(BytesIO(data["video"]), mode="r") as video:
                self.assertFalse(video.streams.audio)
                self.assertEqual(len(list(video.decode(video=0))), 10)
            return {"message_id": 408, "chat": {"type": "private", "id": OWNER}}

        with patch.object(Telegram, "_post", side_effect=upload) as post:
            sent = send_card(self.box, self.settings, None, self.store.folder)
            assert sent
            self.assertEqual((sent.state, sent.message_id), ("sent", 408))
            self.assertIsNone(send_card(self.box, self.settings, None, self.store.folder))
        post.assert_called_once()
        self.assertEqual(
            self.db.execute("SELECT message_id FROM feedback_messages").fetchone()[0], 408
        )

    def test_sender_does_not_fall_back_to_a_second_message_on_timeout(self) -> None:
        self.capture(None)
        self.box.enqueue(1, "Карточка")
        with (
            patch("reels.runtime.sender.video_for_card", return_value=b"movie"),
            patch.object(Telegram, "_post", side_effect=TemporaryError()) as post,
        ):
            result = send_card(self.box, self.settings, None, self.store.folder)
            assert result
            self.assertEqual(result.state, "unknown")
            self.assertIsNone(send_card(self.box, self.settings, None, self.store.folder))
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], "sendVideo")
        self.assertFalse(self.db.execute("SELECT 1 FROM feedback_messages").fetchone())

    def test_review_uses_link_when_only_frames_exist(self) -> None:
        self.capture(None)
        self.feedback.request_review(1)
        receipt = {"message_id": 401, "chat": {"type": "private", "id": OWNER}}
        with patch.object(
            Telegram, "_post", side_effect=[[message(1, "/review reels")], receipt]
        ) as post:
            poll(self.db, self.api, self.settings, BOT, NAME, self.home)
        self.assertEqual(post.call_args.args[0], "sendMessage")
        body = post.call_args.args[1]
        self.assertEqual(body["reply_markup"]["inline_keyboard"][0][0]["url"], LINK)
        self.assertEqual(
            self.db.execute("SELECT message_id FROM feedback_messages").fetchone()[0], 401
        )

    def test_unknown_missing_corrupt_or_swapped_recording_is_never_uploaded(self) -> None:
        path = self.capture(b"\x1aE\xdf\xa3wrong")
        self.assertIsNone(video_for_card(self.db, self.store.folder, CODE.lower()))
        self.assertIsNone(video_for_card(self.db, self.store.folder, CODE))
        moved = path.rename(self.home / "copy")
        self.assertIsNone(video_for_card(self.db, self.store.folder, CODE))
        path.symlink_to(moved)
        self.assertIsNone(video_for_card(self.db, self.store.folder, CODE))
        path.unlink()
        path.write_bytes(b"\x1aE\xdf\xa3other")
        self.assertIsNone(video_for_card(self.db, self.store.folder, CODE))

    @unittest.skipUnless(_HAS_AV, "Установите extra media")
    def test_deleted_cleaning_and_large_recordings_are_excluded(self) -> None:
        self.capture(webm(audio=True))
        self.db.execute("""INSERT INTO media_features
                            SELECT id, 'test', NULL, 1, 1, 'ready' FROM captures""")
        self.db.execute("""INSERT INTO media_frames
                            SELECT capture_id, number, x'01' FROM artifacts WHERE number > 0""")
        with patch("reels.adapters.media.telegram._MAX_BYTES", 10):
            self.assertIsNone(video_for_card(self.db, self.store.folder, CODE))
        self.assertIsNotNone(video_for_card(self.db, self.store.folder, CODE))
        for state in ("deleting", "deleted"):
            self.db.execute("UPDATE media_features SET files_state=?", (state,))
            self.assertIsNone(video_for_card(self.db, self.store.folder, CODE))
