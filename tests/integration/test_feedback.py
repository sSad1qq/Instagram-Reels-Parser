"""Полный обмен с имитацией Bot API, реальная SQLite и перезапуски."""

import json
import os
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from importlib.resources import files
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from reels.adapters.sqlite.collector import CollectorStore
from reels.adapters.sqlite.control import (
    collection_enabled,
    next_offset,
    process_choice,
    process_request,
)
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.feedback import LOCAL_FEEDBACK_SOURCE, Feedback
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.preferences import configure, current_version, load_policy
from reels.adapters.telegram.api import Telegram, TelegramError, TemporaryError
from reels.adapters.telegram.feedback import parse_choice
from reels.application.collector import Limits
from reels.application.feedback import Request
from reels.runtime.bot import Settings, poll
from reels.runtime.sender import DeliveryBlocked, sender

from .schema import remove_scene_changes
from .test_bot import NAME, OWNER, TOKEN, message
from .test_collector import example as capture
from .test_outbox import show
from .test_preferences import PreferenceFixture

CODE = "Demo_01x"
LINK = f"https://www.instagram.com/reel/{CODE}/"
BOT = 123


def click(
    number: int,
    data: str,
    mid: int = 401,
    owner: int = OWNER,
    source: dict[str, object] | None = None,
    **changes: object,
) -> dict[str, Any]:
    return {
        "update_id": number,
        "callback_query": {
            "id": f"query{number}",
            "from": {"is_bot": False, "id": owner},
            "data": data,
            "message": {
                "message_id": mid,
                "date": 12345,
                "from": source or {"is_bot": True, "id": BOT},
                "chat": {"type": "private", "id": owner},
                **changes,
            },
        },
    }


def reason_reply(
    number: int,
    text: str,
    mid: int = 402,
    *,
    user: int = OWNER,
    chat: int = OWNER,
    bot: int = BOT,
    **changes: object,
) -> dict[str, object]:
    target = {
        "from": {"is_bot": True, "id": bot},
        "chat": {"type": "private", "id": chat},
        "message_id": mid,
        "date": 12345,
    }
    return message(number, text, user, reply_to_message=target, **changes)


class LocalFeedbackTests(PreferenceFixture):
    def test_local_rejection_preserves_offsets_and_updates_the_current_profile(self) -> None:
        self.add("Good")
        self.rate("Good", "yes")
        self.add("First")
        self.add("Second")
        configure(self.db, self.owner, focus="english-interaction")
        offset = next_offset(self.db, 23)
        with self.assertRaises(TelegramError):
            Telegram(f"{LOCAL_FEEDBACK_SOURCE}:" + "x" * 24)

        revision = self.feedback.reject_local(2)
        self.assertEqual(self.feedback.reject_local(2), revision)
        self.assertGreater(self.feedback.reject_local(3), revision)
        self.assertEqual(next_offset(self.db, 23), offset)
        self.assertEqual(next_offset(self.db, BOT), 0)
        rows = self.db.execute(
            "SELECT update_id, command FROM bot_updates WHERE bot_id=? ORDER BY id",
            (LOCAL_FEEDBACK_SOURCE,),
        )
        self.assertEqual([tuple(r) for r in rows], [(1, "feedback"), (2, "feedback")])
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_messages").fetchone()[0], 1)
        self.assertIsNone(self.db.execute("SELECT 1 FROM deliveries").fetchone())
        self.assertIsNone(self.db.execute("SELECT 1 FROM active_reviews").fetchone())
        self.assertIsNone(Feedback(self.db, 8).current("First"))
        row = self.feedback.current("First")
        assert row
        self.assertEqual((row["rating"], row["reason"], row["content_signal"]), ("no", None, -1))
        history = self.feedback.request(Request("history", item_id=row["id"]))
        self.assertIn("Харам · локально", history.text)
        self.assertIsNone(current_version(self.db, self.owner))
        policy = load_policy(self.db, self.owner)
        self.assertEqual([e.positive for e in policy.examples], [True, False, False])
        self.assertEqual(self.select()["negative"], 2)
        with open_database(self.path) as reopened:
            self.assertEqual(Feedback(reopened, self.owner).reject_local(2), revision)
            self.assertEqual(reopened.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_local_rejection_requires_confirmed_capture_and_never_overwrites_a_vote(self) -> None:
        self.add("Original")
        show(self.db, 2, "Original")
        self.add("Mismatch")
        self.db.execute("UPDATE shows SET source_url=? WHERE id=3", (LINK,))
        for number in (0, 2, 3, 999):
            with self.subTest(show=number), self.assertRaises(ValueError):
                self.feedback.reject_local(number)
        self.assertIsNone(self.db.execute("SELECT 1 FROM feedback_items").fetchone())
        for rating in ("yes", "unsure"):
            self.rate("Original", rating)
            with self.assertRaisesRegex(ValueError, "другая оценка"):
                self.feedback.reject_local(1)
            self.assertEqual(self.feedback.card("Original").rating, rating)
        self.rate("Original", "no", "style")
        existing = self.feedback.card("Original")
        self.assertEqual(self.feedback.reject_local(1), existing.revision)
        self.assertEqual(self.feedback.card("Original").reason, "style")
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM bot_updates WHERE bot_id=?", (LOCAL_FEEDBACK_SOURCE,)
            ).fetchone()
        )

    def test_local_rejection_rolls_back_both_journal_and_review(self) -> None:
        self.add("Original")
        self.db.execute("""CREATE TEMP TRIGGER fail_vote BEFORE INSERT ON feedback_events
                         BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.feedback.reject_local(1)
        self.assertIsNone(self.feedback.current("Original"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM bot_updates").fetchone())


class FeedbackTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.root / "reels.sqlite3"
        self.settings = Settings(TOKEN, OWNER, None)
        self.settings.save(self.root / "telegram.json")
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.root)}))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Доступ к сети")))
        self.log = self.enterContext(redirect_stdout(StringIO()))
        self.errors = self.enterContext(redirect_stderr(StringIO()))
        self.db = self.enterContext(open_database(self.path))
        self.feedback = Feedback(self.db, OWNER)
        self.box = Outbox(self.db, OWNER)
        self.api = Telegram(TOKEN)
        self.batch: list[dict[str, object]] = []
        self.sends: list[dict[str, Any]] = []
        self.answers: list[dict[str, Any]] = []
        self.edits: list[dict[str, Any]] = []
        self.enterContext(patch.object(Telegram, "_post", side_effect=self.post))

    def post(self, method: str, data: dict[str, Any], timeout: int = 15) -> object:
        self.assertFalse(self.db.in_transaction)
        if method == "getUpdates":
            self.assertEqual(data["allowed_updates"], ["message", "callback_query"])
            return self.batch
        if method == "answerCallbackQuery":
            self.assertLessEqual(len(data["text"]), 200)
            self.answers.append(data)
            return True
        self.assertEqual(data["chat_id"], OWNER)
        if method == "editMessageReplyMarkup":
            self.edits.append(data)
            mid = data["message_id"]
        else:
            self.assertEqual(method, "sendMessage")
            self.sends.append(data)
            mid = 400 + len(self.sends)
        return {"chat": {"type": "private", "id": OWNER}, "message_id": mid}

    def run_batch(self, *updates: dict[str, object]) -> None:
        self.batch = list(updates)
        poll(self.db, self.api, self.settings, BOT, NAME, self.root)

    def start_review(self, *codes: str) -> None:
        for code in codes:
            self.feedback.add(code, "review")
        self.run_batch(message(1, "/review reels"))
        self.assertEqual(len(self.sends), 1)

    def button(self, card: dict[str, Any], name: str) -> str:
        for row in card["reply_markup"]["inline_keyboard"]:
            for button in row:
                if button["text"].removeprefix("✓ ") == name:
                    return str(button["callback_data"])
        self.fail(f"Нет кнопки «{name}»")

    def send(self) -> str:
        show(self.db)
        self.box.enqueue(1, "Ручной выбор")
        sender("run", send=True, delivery_id=1)
        self.assertEqual(self.box.get(1).message_id, 401)
        return str(self.sends[-1]["reply_markup"]["inline_keyboard"][1][1]["callback_data"])

    def rows(self) -> list[tuple[str, str | None]]:
        return [
            (r[0], r[1])
            for r in self.db.execute("SELECT rating, reason FROM feedback_events ORDER BY id")
        ]

    def ask(self) -> str:
        miss = self.send()
        self.run_batch(click(1, miss))
        rows = self.edits[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[4][0]["text"], "Своя причина")
        button = rows[4][0]["callback_data"]
        self.run_batch(click(2, button), click(2, button))
        self.assertEqual(len(self.sends), 2)
        prompt = self.sends[-1]
        self.assertTrue(prompt["reply_markup"]["force_reply"])
        self.assertEqual(prompt["reply_markup"]["input_field_placeholder"], "Напиши свою причину")
        self.assertEqual(prompt["reply_parameters"], {"message_id": 401})
        self.assertIn("Reel №1", prompt["text"])
        self.assertIn("Codex", prompt["text"])
        self.assertEqual(self.rows(), [("no", None)])
        return str(button)

    def test_custom_reason_is_bound_to_question_across_restart_and_remains_in_history(self) -> None:
        button = self.ask()
        note = "Затянутое вступление, развязка предсказуема"
        self.feedback.add(CODE, "example", "Исходная заметка")
        self.batch = [reason_reply(3, note), reason_reply(3, note)]
        with open_database(self.path) as db:
            poll(db, self.api, self.settings, BOT, NAME, self.root)
        self.assertEqual(len(self.sends), 3)
        self.assertIn("Сохранил причину", self.sends[-1]["text"])
        self.assertEqual(self.edits[-1]["message_id"], 401)
        rows = self.edits[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[4][0]["text"], "✓ Своя причина")
        self.assertNotIn(note, str(rows))
        current = self.feedback.current(CODE)
        assert current
        self.assertEqual(current["reason"], "custom")
        self.assertEqual(current["custom_reason"], note)
        self.assertEqual(current["note"], "Исходная заметка")
        self.assertEqual(current["content_signal"], -1)
        self.run_batch(click(4, button), click(5, rows[-1][0]["callback_data"]))
        self.assertIn(note, self.answers[-1]["text"])
        self.assertEqual(len(self.sends), 3)
        self.run_batch(click(6, rows[1][0]["callback_data"]), reason_reply(7, "Поздний ответ"))
        self.assertIn("изменилась", self.sends[-1]["text"])
        current = self.feedback.current(CODE)
        assert current
        self.assertEqual((current["rating"], current["custom_reason"]), ("yes", None))
        self.run_batch(message(8, "/review history 1"), message(9, "/status"))
        self.assertIn(note, self.sends[-2]["text"])
        self.assertNotIn(
            note, self.sends[-1]["text"] + self.log.getvalue() + self.errors.getvalue()
        )
        self.assertEqual(self.rows(), [("no", None), ("no", None), ("yes", None)])
        self.assertNotIn("Поздний ответ".encode(), self.path.read_bytes())

    def test_two_questions_accept_answers_in_reverse_order(self) -> None:
        self.ask()
        self.run_batch(message(3, LINK.replace(CODE, "Other")))
        miss = self.sends[-1]["reply_markup"]["inline_keyboard"][1][1]["callback_data"]
        self.run_batch(click(4, miss, 403))
        button = self.edits[-1]["reply_markup"]["inline_keyboard"][4][0]["callback_data"]
        self.run_batch(click(5, button, 403))
        self.run_batch(
            reason_reply(6, "Много рекламы", 404),
            reason_reply(7, "Затянуто\n  начало"),
            reason_reply(8, "Запоздалый ответ", 404),
        )
        for code, text in ((CODE, "Затянуто начало"), ("Other", "Много рекламы")):
            current = self.feedback.current(code)
            assert current
            self.assertEqual(current["custom_reason"], text)
        self.assertEqual([r["message_id"] for r in self.edits[-2:]], [403, 401])
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_reasons").fetchone()[0], 2)

    def test_unsigned_forwarded_and_unrelated_text_cannot_explain_a_miss(self) -> None:
        self.ask()
        self.run_batch(
            message(3, "Простой текст"),
            reason_reply(4, "Чужой отправитель", user=2),
            reason_reply(5, "Чужая карточка", 401),
            reason_reply(6, "Другой бот", bot=BOT + 1),
            reason_reply(7, "Чужой чат", chat=OWNER + 1),
            reason_reply(8, "Пересылка", forward_origin={}),
            reason_reply(9, "/status"),
        )
        self.assertEqual(len(self.sends), 3)
        self.assertIn("Показов", self.sends[-1]["text"])
        for i, invalid in enumerate((" ", "а" * 301, LINK, "\x00причина"), 10):
            self.run_batch(reason_reply(i, invalid))
            self.assertIn("300", self.sends[-1]["text"])
        self.assertEqual(self.rows(), [("no", None)])
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_items").fetchone()[0], 1)
        self.run_batch(reason_reply(14, "Слишком много текста"))
        self.assertEqual(len(self.rows()), 2)

    def test_reason_rollback_lost_confirmation_and_no_prompt_receipt(self) -> None:
        self.ask()
        self.db.execute("""CREATE TEMP TRIGGER fail_reason BEFORE INSERT ON feedback_reasons
                        BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_batch(reason_reply(3, "Причина"))
        self.assertEqual(next_offset(self.db, BOT), 3)
        self.assertEqual(self.rows(), [("no", None)])
        self.db.execute("DROP TRIGGER fail_reason")
        with patch.object(Telegram, "send", side_effect=TemporaryError()) as send:
            self.run_batch(reason_reply(3, "Причина"))
            self.run_batch(reason_reply(3, "Причина"))
            send.assert_called_once()
        self.assertEqual(next_offset(self.db, BOT), 4)
        button = self.edits[-1]["reply_markup"]["inline_keyboard"][4][0]["callback_data"]
        with patch.object(Telegram, "ask_reason", side_effect=TemporaryError()) as ask:
            self.run_batch(click(4, button), click(4, button))
            ask.assert_called_once()
        self.run_batch(reason_reply(5, "Непривязанный ответ", 403))
        self.assertEqual(len(self.rows()), 2)
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_prompts").fetchone()[0], 1)

    def test_long_reason_history_keeps_every_message_and_fits_telegram(self) -> None:
        self.ask()
        notes = [f"{i:02} " + "🔥" * 297 for i in range(10)]
        self.run_batch(reason_reply(3, notes[0]))
        number = 4
        for note in notes[1:]:
            button = self.edits[-1]["reply_markup"]["inline_keyboard"][4][0]["callback_data"]
            self.run_batch(click(number, button))
            self.run_batch(reason_reply(number + 1, note, 400 + len(self.sends)))
            number += 2
        history = self.edits[-1]["reply_markup"]["inline_keyboard"][-1][0]["callback_data"]
        self.run_batch(click(number, history))
        self.assertLessEqual(len(self.answers[-1]["text"].encode("utf-16-le")), 400)
        self.assertIn("/review history 1", self.answers[-1]["text"])
        pages = []
        command = "/review history 1"
        for i in range(1, 5):
            self.run_batch(message(number + i, command))
            page = self.sends[-1]["text"]
            self.assertLessEqual(len(page.encode("utf-16-le")), 8192)
            pages.append(page)
            if "Ещё — " not in page:
                break
            command = page.rsplit("Ещё — ", 1)[1]
        self.assertEqual(len(pages), 2)
        for note in notes:
            self.assertEqual("".join(pages).count(note), 1)

    def test_rating_labels_keep_existing_callbacks_and_match_help(self) -> None:
        self.run_batch(message(1, LINK), message(2, "/help"))
        markup = self.sends[0]["reply_markup"]
        yes, no, unsure = markup["inline_keyboard"][1]
        self.assertEqual(
            [yes["text"], no["text"], unsure["text"]], ["Халяль", "Харам", "Не уверен"]
        )
        self.assertIn("После «Харам» выбери причину", self.sends[1]["text"])
        key = self.db.execute("SELECT button_key FROM feedback_messages").fetchone()[0]
        self.assertEqual(yes["callback_data"], f"f:{key}:yes")
        self.assertEqual(no["callback_data"], f"f:{key}:no")
        self.assertEqual(unsure["callback_data"], f"f:{key}:unsure")
        # Нажатие на старой клавиатуре приходит с прежними подписями.
        yes["text"], no["text"] = "Подходит", "Мимо"
        self.run_batch(click(3, f"f:{key}:no", reply_markup=markup))
        self.assertEqual(self.rows(), [("no", None)])
        self.assertIn("Харам", self.answers[-1]["text"])
        updated = self.edits[-1]["reply_markup"]["inline_keyboard"][1]
        self.assertEqual([b["text"] for b in updated], ["Халяль", "✓ Харам", "Не уверен"])
        self.assertEqual(updated[1]["callback_data"], no["callback_data"])

    def test_delivery_miss_reason_correction_history_and_restart(self) -> None:
        miss = self.send()
        self.run_batch(click(1, miss), click(1, miss))
        self.assertEqual(self.rows(), [("no", None)])
        self.assertEqual(len(self.answers), 1)
        self.assertEqual(self.answers[0]["callback_query_id"], "query1")
        self.assertEqual(self.edits[-1]["message_id"], 401)
        rows = self.edits[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[1][1]["text"], "✓ Харам")
        self.assertEqual(
            [b["text"] for r in rows[2:4] for b in r],
            ["Сюжет", "Подача", "Мало просмотров", "Уже видел"],
        )
        reason = rows[3][0]["callback_data"]
        yes = rows[1][0]["callback_data"]
        self.run_batch(click(2, reason))
        current = self.feedback.current(CODE)
        assert current
        self.assertIsNone(current["content_signal"])
        self.assertEqual(current["reason"], "views")
        self.run_batch(click(3, yes))
        corrected = self.edits[-1]["reply_markup"]
        self.assertEqual(corrected["inline_keyboard"][1][0]["text"], "✓ Халяль")
        self.assertEqual(len(corrected["inline_keyboard"]), 3)
        history = corrected["inline_keyboard"][-1][0]["callback_data"]
        self.run_batch(click(4, yes, reply_markup=corrected), click(5, history))
        self.assertEqual(len(self.edits), 3)
        self.assertTrue(self.answers[-1]["show_alert"])
        self.assertIn("Халяль\nХарам · мало просмотров\nХарам", self.answers[-1]["text"])
        self.run_batch(click(6, reason), click(7, miss), click(8, reason))
        self.assertIn("изменилась", self.answers[-1]["text"])
        self.run_batch(click(9, yes), message(10, "/status"))
        self.assertIn("Халяль — 1", self.sends[-1]["text"])
        self.assertIn("Харам — 0", self.sends[-1]["text"])
        self.assertEqual(len(self.sends), 2)
        with open_database(self.path) as reopened:
            self.assertEqual(next_offset(reopened, BOT), 11)
            self.assertIsNone(process_choice(reopened, BOT, 2, OWNER, 401, parse_choice(reason)))
            saved = Feedback(reopened, OWNER).current(CODE)
            assert saved
            self.assertEqual(
                (saved["rating"], saved["reason"], saved["content_signal"]), ("yes", None, 1)
            )
            self.assertEqual(
                self.rows(),
                [("no", None), ("no", "views"), ("yes", None), ("no", None), ("yes", None)],
            )
            self.assertEqual(Outbox(reopened, OWNER).get(1).attempts, 1)
        for hidden in (miss, TOKEN, CODE, str(OWNER), "query1"):
            self.assertNotIn(hidden, self.log.getvalue() + self.errors.getvalue())

    def test_examples_are_not_shows_and_multiple_messages_share_one_rating(self) -> None:
        self.run_batch(
            message(1, f"/example@SAMPLE_BOT {LINK}?igsh=HIDDEN Нравится диалог"),
            message(2, f"https://instagram.com/author/reels/{CODE}#PRIVATE"),
            message(3, LINK.replace(CODE, CODE.lower())),
        )
        self.assertIn("Записи в базе пока нет", self.sends[0]["text"])
        for table in ("shows", "publications", "jobs", "deliveries", "feedback_events"):
            self.assertEqual(self.db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_items").fetchone()[0], 2)
        current = self.feedback.current(CODE)
        assert current
        self.assertEqual((current["note"], current["origin"]), ("Нравится диалог", "example"))
        for private in ("HIDDEN", "PRIVATE", "igsh=", "query1", TOKEN):
            self.assertNotIn(private.encode(), self.path.read_bytes())
        for data in self.sends:
            self.assertNotIn("Нравится диалог", str(data))
        buttons = self.sends[0]["reply_markup"]["inline_keyboard"]
        self.assertEqual(buttons[0][0]["url"], LINK)
        self.run_batch(click(4, buttons[1][0]["callback_data"]))
        other = self.sends[1]["reply_markup"]["inline_keyboard"]
        self.run_batch(click(5, other[1][2]["callback_data"], 402))
        self.assertEqual(self.rows(), [("yes", None), ("unsure", None)])
        current = self.feedback.current(CODE)
        assert current
        self.assertIsNone(current["content_signal"])
        self.assertIsNone(Feedback(self.db, OWNER + 1).current(CODE))
        self.run_batch(message(6, "/review reels"))
        self.assertIn("После оценки пришлю следующий", self.sends[-1]["text"])
        keyboard = self.sends[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(keyboard[1][2]["text"], "✓ Не уверен")
        self.assertEqual(keyboard[2][0]["text"], "Пропустить")
        self.run_batch(message(7, "/review reels 1"))
        self.assertIn(CODE.lower(), self.sends[-1]["text"])
        self.run_batch(message(8, "/review history 1"))
        self.assertIn("Не уверен", self.sends[-1]["text"])
        self.assertIn("Халяль", self.sends[-1]["text"])
        show(self.db)
        self.box.enqueue(1, "Тест")
        sender("run", send=True, delivery_id=1)
        self.assertEqual(
            self.sends[-1]["reply_markup"]["inline_keyboard"][1][2]["text"], "✓ Не уверен"
        )
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_items").fetchone()[0], 2)

    def test_invalid_links_and_untrusted_examples_are_rejected(self) -> None:
        invalid = (
            "https://instagram.com/reels/audio/123/",
            "https://instagram.com/reel/create/",
            "https://instagram.com@other.example/reel/Code/",
            "https://instagram.com.example/reel/Code/",
            "http://instagram.com/reel/Code/",
            "https://instagram.com/p/Code/",
            "https://instagram.com/reel/" + "a" * 129,
            "https://instagram.com/reel/Code/%2F",
            LINK + " " + LINK,
            LINK + " не сохранять",
            "/example " + LINK + " " + "x" * 301,
            "/example " + LINK + " https://example.com",
            "/example " + LINK + " \x00",
        )
        self.run_batch(*(message(i, text) for i, text in enumerate(invalid, 1)))
        self.assertEqual(len(self.sends), len(invalid))
        self.assertTrue(all("/example" in data["text"] for data in self.sends))
        self.run_batch(
            message(21, LINK, user=2),
            message(22, LINK, forward_origin={}),
            message(23, "/example@other_bot " + LINK),
            message(24, LINK, chat={"id": OWNER, "type": "group"}),
        )
        self.assertEqual(len(self.sends), len(invalid))
        self.assertEqual(self.db.execute("SELECT count(*) FROM feedback_items").fetchone()[0], 0)

    def test_foreign_or_invalid_callbacks_cannot_set_ratings_or_control_bot(self) -> None:
        miss = self.send()
        events = [
            click(1, miss, owner=3),
            click(2, miss, chat={"type": "supergroup", "id": OWNER}),
            click(3, miss, chat={"type": "private", "id": OWNER + 1}),
            click(4, miss, forward_origin={}),
            click(5, miss, source={"is_bot": True, "id": BOT + 1}),
            click(6, miss, source={"is_bot": False, "id": BOT}),
            click(7, miss, date=0),
            click(8, miss, mid=True),
            click(9, miss, mid=2**63),
            click(10, miss, via_bot={}),
            click(11, miss),
        ]
        del events[-1]["callback_query"]["message"]
        self.run_batch(*events)
        self.assertEqual(next_offset(self.db, BOT), 12)
        self.assertFalse(self.answers)
        self.run_batch(
            click(12, miss, mid=402),
            click(13, "/pause"),
            click(14, "f:" + "f" * 20 + ":yes"),
            click(15, miss + ":1"),
            click(16, miss[:-2] + "views:123"),
            click(17, miss[:-2] + "plot:" + str(2**63)),
            click(18, miss + "a" * 1000),
        )
        self.assertEqual(len(self.answers), 7)
        self.assertFalse(self.edits)
        self.assertEqual(self.rows(), [])
        self.assertTrue(collection_enabled(self.db))
        for bot, owner in ((BOT + 1, OWNER), (BOT, OWNER + 1)):
            process_choice(self.db, bot, 22, owner, 401, parse_choice(miss))
        self.assertEqual(self.rows(), [])

    def test_db_failure_rolls_back_feedback_and_offset_network_failure_does_not(self) -> None:
        miss = self.send()
        self.db.execute("""CREATE TEMP TRIGGER fail_vote AFTER INSERT ON feedback_events
                        BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_batch(click(1, miss))
        self.assertEqual(next_offset(self.db, BOT), 0)
        self.assertFalse(self.answers)
        self.assertEqual(self.rows(), [])
        self.db.execute("DROP TRIGGER fail_vote")

        def disconnect(*args: object, **kwargs: object) -> None:
            self.assertFalse(self.db.in_transaction)
            with open_database(self.path) as observer:
                self.assertEqual(next_offset(observer, BOT), 2)
            raise TemporaryError()

        with (
            patch.object(Telegram, "answer", side_effect=disconnect) as answer,
            patch.object(Telegram, "edit", side_effect=disconnect) as edit,
        ):
            self.run_batch(click(1, miss))
            self.run_batch(click(1, miss))
            answer.assert_called_once()
            edit.assert_called_once()
        self.assertEqual(self.rows(), [("no", None)])
        self.assertEqual(len(self.sends), 1)
        self.run_batch(click(2, miss))
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.rows(), [("no", None)])

    def test_v13_upgrade_keeps_old_review_buttons_but_does_not_start_a_pass(self) -> None:
        self.start_review("First", "Second")
        remove_scene_changes(self.db)
        self.db.executescript("DROP TABLE active_reviews; PRAGMA user_version=13;")
        self.batch = [click(2, self.button(self.sends[0], "Халяль"))]
        with open_database(self.path) as upgraded:
            self.assertEqual(upgraded.execute("PRAGMA user_version").fetchone()[0], 15)
            self.assertFalse(upgraded.execute("SELECT 1 FROM active_reviews").fetchone())
            poll(upgraded, self.api, self.settings, BOT, NAME, self.root)
            self.assertFalse(upgraded.execute("PRAGMA foreign_key_check").fetchall())
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.rows(), [("yes", None)])
        self.run_batch(message(3, "/review reels"))
        self.assertIn("Second", self.sends[-1]["text"])

    def test_v5_upgrade_keeps_old_sent_cards_and_does_not_expose_unconfirmed(self) -> None:
        path = self.root / "v5.db"
        folder = files("reels.adapters.sqlite")
        with closing(sqlite3.connect(path, autocommit=True)) as old:
            old.row_factory = sqlite3.Row
            for name in (
                "001_storage.sql",
                "002_jobs.sql",
                "003_collector.sql",
                "004_bot_control.sql",
                "005_outbox.sql",
            ):
                old.executescript(folder.joinpath(name).read_text())
            old.execute("PRAGMA application_id = 0x5245454C")
            old.execute("PRAGMA user_version = 5")
            old.execute("UPDATE control_settings SET collection_enabled = 0")
            old.execute("INSERT INTO bot_updates(bot_id,update_id,command) VALUES (123,9,'review')")
            show(old)
            show(old, 2, "Unclear")
            box = Outbox(old, OWNER)
            box.enqueue(1, "Тест")
            box.enqueue(2, "Тест")
            old.execute("""UPDATE deliveries SET state = 'sent', message_id = 100,
                        attempts = 1, available_at_ms = NULL WHERE id = 1""")
            old.execute("""INSERT INTO delivery_attempts
                        VALUES(1, 1, 1000, 1001, 'sent', '1234567890', NULL, NULL)""")
            # В схеме 5 ещё нет блокировки восстановления, которую проверяет claim.
            old.execute("""UPDATE deliveries SET state = 'unknown',
                        attempts = 1, available_at_ms = NULL WHERE id = 2""")
            old.execute("""INSERT INTO delivery_attempts
                        VALUES(2, 1, 2000, 2001, 'unknown', '9876543210', NULL, NULL)""")
            key = box.to_review()[0].key
            before = [tuple(row) for row in old.execute("SELECT * FROM deliveries ORDER BY id")]
        original = path.read_bytes()
        migration = "006_feedback.sql"
        (self.root / migration).write_text(folder.joinpath(migration).read_text() + "\nINVALID;")
        with (
            patch("reels.adapters.sqlite.database.files", return_value=self.root),
            self.assertRaises(sqlite3.OperationalError),
            open_database(path),
        ):
            self.fail("Открыта частично обновлённая база")
        self.assertEqual(original, path.read_bytes())
        for _ in range(2):
            with open_database(path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertFalse(collection_enabled(db))
                self.assertEqual(next_offset(db, BOT), 10)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(
                    [tuple(row) for row in db.execute("SELECT * FROM deliveries ORDER BY id")],
                    before,
                )
                store = Feedback(db, OWNER)
                self.assertIsNone(store.current("Unclear"))
                self.assertIsNotNone(store.current(CODE))
                self.assertFalse(Feedback(db, OWNER + 1).request(Request("reels")).card)
        with open_database(path) as db:
            self.assertTrue(Outbox(db, OWNER).resolve(key, "sent"))
            self.assertIsNotNone(Feedback(db, OWNER).current("Unclear"))
            self.assertEqual(db.execute("SELECT count(*) FROM feedback_messages").fetchone()[0], 0)

    def test_review_advances_once_per_card_and_defers_unsure_until_another_pass(self) -> None:
        self.start_review("First", "Second", "Third", "Fourth")
        yes = self.button(self.sends[0], "Халяль")
        self.run_batch(click(2, yes), click(2, yes), click(3, yes))
        self.assertEqual(len(self.sends), 2)
        self.assertIn("Second", self.sends[-1]["text"])
        unsure = self.button(self.sends[1], "Не уверен")
        self.run_batch(click(4, unsure, 402))
        self.assertIn("Third", self.sends[-1]["text"])
        self.run_batch(click(5, self.button(self.sends[2], "Харам"), 403))
        self.assertEqual(len(self.sends), 3)
        self.assertIn("Выбери причину", self.answers[-1]["text"])
        reason = self.button(self.edits[-1], "Подача")
        self.run_batch(click(6, reason, 403), click(7, reason, 403))
        self.assertEqual(len(self.sends), 4)
        self.assertIn("Fourth", self.sends[-1]["text"])
        self.run_batch(click(8, self.button(self.sends[3], "Халяль"), 404))
        self.assertIn("Вернуться к отложенным", self.sends[4]["text"])
        self.assertFalse(self.db.execute("SELECT 1 FROM active_reviews").fetchone())
        self.assertEqual(
            self.rows(),
            [("yes", None), ("unsure", None), ("no", None), ("no", "style"), ("yes", None)],
        )
        self.run_batch(message(9, "/review reels"))
        self.assertIn("Second", self.sends[5]["text"])
        self.run_batch(click(10, self.button(self.sends[5], "Не уверен"), 406))
        self.assertEqual(len(self.rows()), 5)
        self.assertIn("Вернуться к отложенным", self.sends[6]["text"])
        self.assertEqual(len(self.sends), 7)
        self.assertFalse(self.db.execute("SELECT 1 FROM deliveries").fetchone())

    def test_review_waits_for_valid_custom_reason_across_restart(self) -> None:
        self.start_review("First", "Second")
        self.run_batch(click(2, self.button(self.sends[0], "Харам")))
        self.run_batch(click(3, self.button(self.edits[-1], "Своя причина")))
        self.assertTrue(self.sends[-1]["reply_markup"]["force_reply"])
        self.run_batch(reason_reply(4, "а" * 301))
        self.assertIn("Ответь ещё раз", self.sends[2]["text"])
        self.assertEqual(self.rows(), [("no", None)])
        self.batch = [reason_reply(5, "Растянули вступление")] * 2
        with open_database(self.path) as reopened:
            poll(reopened, self.api, self.settings, BOT, NAME, self.root)
        self.assertEqual(len(self.sends), 4)
        self.assertIn("Сохранил причину", self.sends[3]["text"])
        self.assertIn("Second", self.sends[3]["text"])
        self.assertNotIn("Растянули", self.sends[3]["text"])
        saved = self.feedback.current("First")
        assert saved
        self.assertEqual(saved["custom_reason"], "Растянули вступление")
        self.run_batch(reason_reply(6, "Поздний ответ"))
        self.assertIn("уже изменилась", self.sends[-1]["text"])
        self.run_batch(click(7, self.button(self.sends[3], "Халяль"), 404))
        self.assertIn("Все ролики в очереди оценены", self.sends[-1]["text"])
        self.assertEqual(len(self.sends), 6)

    def test_skip_works_once_and_cannot_bypass_an_outstanding_reason(self) -> None:
        self.start_review("First", "Second", "Third")
        skip = self.button(self.sends[0], "Пропустить")
        self.run_batch(click(2, skip), click(3, skip))
        self.assertEqual(len(self.sends), 2)
        self.assertEqual(self.rows(), [])
        self.run_batch(click(4, self.button(self.sends[1], "Харам"), 402))
        preset = self.button(self.edits[-1], "Сюжет")
        self.assertNotIn("Пропустить", str(self.edits[-1]))
        self.assertNotIn("Без причины", str(self.edits[-1]))
        self.run_batch(click(5, self.button(self.edits[-1], "Своя причина"), 402))
        self.run_batch(click(6, self.button(self.sends[1], "Пропустить"), 402))
        self.assertEqual(len(self.sends), 3)
        self.assertEqual(self.rows(), [("no", None)])
        self.run_batch(click(7, preset, 402))
        self.assertIn("Third", self.sends[-1]["text"])
        self.run_batch(reason_reply(8, "Запоздалый ответ", 403))
        self.assertIn("уже изменилась", self.sends[-1]["text"])
        self.assertEqual(len(self.sends), 5)
        self.assertEqual(self.rows(), [("no", None), ("no", "plot")])
        self.run_batch(click(9, self.button(self.sends[3], "Халяль"), 404))
        self.assertIn("Вернуться к отложенным", self.sends[-1]["text"])
        self.run_batch(message(10, "/review reels"))
        self.assertIn("First", self.sends[-1]["text"])

    def test_only_latest_review_card_advances_not_corrections_examples_or_history(self) -> None:
        self.start_review("First", "Second", "Third")
        self.run_batch(message(2, "/review reels 1"), message(3, LINK))
        self.run_batch(
            click(4, self.button(self.sends[0], "Халяль")),
            click(5, self.button(self.sends[2], "Халяль"), 403),
            click(6, self.button(self.sends[0], "Харам")),
        )
        self.run_batch(click(7, self.button(self.edits[-1], "История оценок")))
        self.assertEqual(len(self.sends), 3)
        self.run_batch(click(8, self.button(self.sends[1], "Халяль"), 402))
        self.assertEqual(len(self.sends), 4)
        self.assertIn("Third", self.sends[-1]["text"])
        self.run_batch(message(9, "/review reels 99"))
        self.run_batch(click(10, self.button(self.sends[3], "Халяль"), 404))
        self.assertEqual(len(self.sends), 5)
        self.assertFalse(self.db.execute("SELECT 1 FROM active_reviews").fetchone())

    def test_review_rollback_keeps_position_but_uncertain_send_does_not_repeat(self) -> None:
        self.start_review("First", "Second")
        yes = self.button(self.sends[0], "Халяль")
        self.db.execute("""CREATE TEMP TRIGGER fail_vote AFTER INSERT ON feedback_events
                        BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.run_batch(click(2, yes))
        self.assertEqual(next_offset(self.db, BOT), 2)
        self.assertTrue(self.db.execute("SELECT 1 FROM active_reviews").fetchone())
        self.db.execute("DROP TRIGGER fail_vote")
        with (
            patch.object(Telegram, "edit", side_effect=TemporaryError()),
            patch.object(Telegram, "_receipt", side_effect=TemporaryError()),
        ):
            self.run_batch(click(2, yes), click(2, yes), click(3, yes))
        self.assertEqual(self.rows(), [("yes", None)])
        self.assertEqual(len(self.sends), 2)
        self.assertFalse(self.db.execute("SELECT 1 FROM active_reviews").fetchone())
        self.run_batch(click(4, self.button(self.sends[1], "Халяль"), 402))
        self.assertIn("Кнопка недоступна", self.answers[-1]["text"])
        self.run_batch(message(5, "/review reels"))
        self.assertEqual(len(self.sends), 3)
        self.assertIn("Second", self.sends[-1]["text"])

    def test_review_uses_latest_known_views_for_this_reel_and_keeps_zero(self) -> None:
        from dataclasses import replace
        from datetime import timedelta

        from reels.adapters.sqlite.storage import save_sample
        from reels.adapters.synthetic import synthetic_observation
        from reels.application.probe import Sample
        from reels.domain.observation import Metric
        from reels.domain.statistics import Details

        show(self.db)
        original = synthetic_observation()
        for pos, code, views in (
            (2, CODE, Metric(raw="8,815", value=8815)),
            (3, CODE, None),  # Повтор без замера не затирает известный счётчик.
            (4, "Other", Metric(raw="0", value=0)),
            (5, "Missing", None),
        ):
            obs = replace(
                original,
                position=pos,
                reel_code=code,
                source_url=f"https://www.instagram.com/reel/{code}/",
                views=None,
                likes=Metric(raw="456", value=456),
            )
            details = Details(
                profile_views=views,
                views_checked_at=obs.observed_at + timedelta(seconds=pos),
                author_index=0 if views else None,
            )
            save_sample(self.db, obs.session_id, Sample(pos, obs, None, details=details))
        self.start_review(CODE, "Other", "Missing")
        self.assertIn("Просмотры — 8 815", self.sends[0]["text"])
        self.run_batch(click(2, self.button(self.sends[0], "Халяль"), 401))
        self.assertIn("Просмотры — 0", self.sends[1]["text"])
        self.run_batch(click(3, self.button(self.sends[1], "Халяль"), 402))
        self.assertIn("Просмотры — нет данных", self.sends[2]["text"])
        self.assertNotIn("456", self.sends[2]["text"])

    def test_publication_date_in_manual_review_and_link_uses_only_this_reel(self) -> None:
        show(self.db)
        show(self.db, 2)
        show(self.db, 3, CODE.lower())
        self.db.executemany(
            "UPDATE shows SET published_at=? WHERE id=?",
            [("вчера", 1), ("2025-12-29", 2), ("2024-01-01", 3)],
        )
        self.db.execute(
            """INSERT INTO detail_checks
               (show_id, post_time, post_checked_at, pages, scrolls, elapsed_ms)
               VALUES (1, '2025-12-29T02:05:00+03:00', '2026-01-01T12:05:00Z', 1, 0, 100)"""
        )
        self.feedback.request_review(2)
        self.run_batch(message(1, "/review reels"), message(2, LINK))
        self.assertEqual(len(self.sends), 2)
        for answer in self.sends:
            self.assertIn("Опубликовано 28.12.2025 23:05 UTC", answer["text"])
            self.assertNotIn("01.01.2024", answer["text"])
        self.run_batch(message(3, LINK.replace(CODE, "Unknown")))
        self.assertIn("Дата публикации неизвестна", self.sends[-1]["text"])

    def test_manual_review_is_separate_from_delivery_and_has_no_send_side_effect(self) -> None:
        show(self.db)
        show(self.db, 2, "Other")
        self.box.enqueue(1, "Тест")
        candidate = self.box.claim()
        assert candidate
        self.box.finish(candidate, "unknown")
        key = self.box.to_review()[0].key
        with self.assertRaises(ValueError):
            self.feedback.request_review(3)
        for _ in range(2):
            self.feedback.request_review(2)
        self.run_batch(message(1, "/review"), message(2, "/review reels"))
        self.assertIn(f"/review sent {key}", self.sends[0]["text"])
        self.assertIn("/review reels", self.sends[0]["text"])
        self.assertIn("Other", self.sends[1]["text"])
        yes = self.sends[1]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        self.run_batch(click(3, yes, 402), message(4, "/review reels"))
        self.assertIn("Нет роликов", self.sends[-1]["text"])
        self.assertEqual(self.box.to_review()[0].key, key)
        self.assertEqual(self.box.get(1).state, "unknown")
        self.assertEqual(self.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 1)

    def test_lost_example_receipt_keeps_link_and_rejects_unconfirmed_button(self) -> None:
        self.batch = [message(1, LINK)]
        with patch.object(Telegram, "_receipt", side_effect=TemporaryError()):
            for _ in range(2):
                poll(self.db, self.api, self.settings, BOT, NAME, self.root)
        self.assertEqual(len(self.sends), 1)
        yes = self.sends[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        self.run_batch(click(2, yes), message(3, "/review reels"))
        self.assertIn("Кнопка недоступна", self.answers[0]["text"])
        self.assertEqual(self.rows(), [])
        self.assertIn(CODE, self.sends[-1]["text"])
        self.assertIsNotNone(self.feedback.current(CODE))

    def test_failed_card_binding_cannot_trigger_automatic_resend(self) -> None:
        self.db.execute("""CREATE TRIGGER fail_binding AFTER INSERT ON feedback_messages
                           BEGIN SELECT RAISE(ABORT, 'fail'); END""")
        with self.assertRaises(sqlite3.IntegrityError):
            self.send()
        self.assertEqual(self.box.get(1).state, "sending")
        self.assertIsNone(self.feedback.current(CODE))
        self.assertEqual(self.box.recover(), 1)
        with self.assertRaises(DeliveryBlocked):
            sender("run", send=True, delivery_id=1)
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.box.get(1).state, "unknown")
        self.assertEqual(self.box.get(1).attempts, 1)

    def test_all_reasons_are_versioned_and_history_paginates(self) -> None:
        miss = self.send()
        self.run_batch(click(1, miss))
        key = miss.split(":")[1]
        for i in range(2, 26):
            reason = ("plot", "style", "views", "seen")[i % 4]
            self.run_batch(click(i, f"f:{key}:{reason}:{i - 1}"))
            current = self.feedback.current(CODE)
            assert current
            self.assertEqual(current["reason"], reason)
            self.assertEqual(current["content_signal"], -1 if i % 4 < 2 else None)
        self.run_batch(click(26, f"f:{key}:history"))
        self.assertIn("/review history 1", self.answers[-1]["text"])
        self.run_batch(message(27, "/review history 1"))
        self.assertIn("/review history 1 6", self.sends[-1]["text"])
        self.run_batch(message(28, "/review history 1 6"))
        self.assertEqual(self.sends[-1]["text"].count("Харам"), 5)
        self.assertNotIn("Ещё", self.sends[-1]["text"])
        private = process_request(self.db, BOT, 29, OWNER + 1, Request("history", item_id=1))
        assert private
        self.assertIn("Нет оценок", private.text)

    def test_demo_runs_without_configuration_and_cli_only_marks_bound_shows(self) -> None:
        empty = self.root / "absent"
        cmd = [sys.executable, "-I", "-m", "reels", "feedback"]
        result = subprocess.run(
            [*cmd, "demo"],
            env={"REELS_HOME": str(empty)},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertFalse(empty.exists())
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertEqual(data["history"], ["Харам", "Харам · мало просмотров", "Халяль"])
        self.assertEqual(data["current"], "Халяль")
        self.assertTrue(data["duplicate_ignored"])
        show(self.db)
        for args in (["--trial", "other"], []):
            result = subprocess.run(
                [*cmd, "review", "--show", "1", *args],
                env={"REELS_HOME": str(self.root)},
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 1 if args else 0)
            self.assertEqual(self.feedback.current(CODE) is None, bool(args))
            self.assertNotIn(TOKEN, result.stderr + result.stdout)
        self.assertIn("/review reels", result.stdout)
        self.assertEqual(self.db.execute("SELECT count(*) FROM deliveries").fetchone()[0], 0)

    def test_later_capture_links_only_the_correct_code_and_keeps_the_owners_rating(self) -> None:
        self.run_batch(message(1, LINK))
        yes = self.sends[-1]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        self.run_batch(click(2, yes))
        store = CollectorStore(self.db, self.root, Limits())
        store.save("lower", capture("lower", CODE.lower()))
        previous = self.feedback.current(CODE)
        assert previous
        self.assertFalse(previous["has_capture"])
        self.assertIsNone(self.feedback.current(CODE.lower()))
        self.assertEqual(store.save("exact", capture("exact", CODE)), ("new_reel", 7))
        linked = self.feedback.current(CODE)
        assert linked
        self.assertTrue(linked["has_capture"])
        self.assertEqual(linked["event_id"], previous["event_id"])
        self.assertEqual(linked["rating"], "yes")
        self.assertEqual(self.db.execute("SELECT count(*) FROM jobs").fetchone()[0], 2)
        self.run_batch(message(3, LINK))
        self.assertNotIn("Записи в базе пока нет", self.sends[-1]["text"])
        self.assertEqual(self.rows(), [("yes", None)])

    def test_other_card_or_different_owner_cannot_reuse_a_real_button(self) -> None:
        self.run_batch(message(1, LINK), message(2, LINK.replace(CODE, "Other")))
        first = self.sends[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
        second = self.sends[1]["reply_markup"]["inline_keyboard"][1][1]["callback_data"]
        self.run_batch(click(3, first, 402), click(4, second, 401))
        self.assertFalse(self.rows())
        self.run_batch(click(5, first), click(6, second, 402))
        self.assertEqual(self.rows(), [("yes", None), ("no", None)])
        other = Feedback(self.db, OWNER + 1)
        other.add(CODE, "example")
        other.bind(other.card(CODE), BOT, 401)
        process_choice(self.db, BOT, 7, OWNER + 1, 401, parse_choice(first))
        saved = other.current(CODE)
        assert saved
        self.assertIsNone(saved["rating"])
        self.assertEqual(self.rows(), [("yes", None), ("no", None)])
