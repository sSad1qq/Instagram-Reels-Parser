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
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.telegram.api import Telegram, TemporaryError
from reels.adapters.telegram.feedback import parse_choice
from reels.application.collector import Limits
from reels.application.feedback import Request
from reels.runtime.bot import Settings, poll
from reels.runtime.sender import DeliveryBlocked, sender

from .test_bot import NAME, OWNER, TOKEN, message
from .test_collector import example as capture
from .test_outbox import show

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

    def test_delivery_miss_reason_correction_history_and_restart(self) -> None:
        miss = self.send()
        self.run_batch(click(1, miss), click(1, miss))
        self.assertEqual(self.rows(), [("no", None)])
        self.assertEqual(len(self.answers), 1)
        self.assertEqual(self.answers[0]["callback_query_id"], "query1")
        self.assertEqual(self.edits[-1]["message_id"], 401)
        rows = self.edits[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(rows[1][1]["text"], "✓ Мимо")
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
        self.assertEqual(corrected["inline_keyboard"][1][0]["text"], "✓ Подходит")
        self.assertEqual(len(corrected["inline_keyboard"]), 3)
        history = corrected["inline_keyboard"][-1][0]["callback_data"]
        self.run_batch(click(4, yes, reply_markup=corrected), click(5, history))
        self.assertEqual(len(self.edits), 3)
        self.assertTrue(self.answers[-1]["show_alert"])
        self.assertIn("Подходит\nМимо · мало просмотров\nМимо", self.answers[-1]["text"])
        self.run_batch(click(6, reason), click(7, miss), click(8, reason))
        self.assertIn("изменилась", self.answers[-1]["text"])
        self.run_batch(click(9, yes), message(10, "/status"))
        self.assertIn("Подходит — 1", self.sends[-1]["text"])
        self.assertIn("Мимо — 0", self.sends[-1]["text"])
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
        self.assertIn("/review reels 1", self.sends[-1]["text"])
        keyboard = self.sends[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(keyboard[1][2]["text"], "✓ Не уверен")
        self.run_batch(message(7, "/review reels 1"))
        self.assertIn(CODE.lower(), self.sends[-1]["text"])
        self.run_batch(message(8, "/review history 1"))
        self.assertIn("Не уверен", self.sends[-1]["text"])
        self.assertIn("Подходит", self.sends[-1]["text"])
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
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 12)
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
        self.assertEqual(self.sends[-1]["text"].count("Мимо"), 5)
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
        self.assertEqual(data["history"], ["Мимо", "Мимо · мало просмотров", "Подходит"])
        self.assertEqual(data["current"], "Подходит")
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
