"""Отдельный отправитель и управление во время запроса. Без внешней сети."""

import json
import os
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from multiprocessing import get_context
from multiprocessing.connection import Connection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from reels.adapters.sqlite.control import collection_enabled, next_offset
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.telegram.api import Telegram, TemporaryError, Update
from reels.application.feedback import Card
from reels.runtime.bot import Settings, poll
from reels.runtime.cli import main
from reels.runtime.sender import sender

from .test_bot import NAME, OWNER, TOKEN, message
from .test_outbox import show


def _blocked_sender(root: Path, pipe: Connection) -> None:
    def wait(owner: int, text: str, *, card: Card) -> int:
        pipe.send("sending")
        Event().wait(30)
        raise TimeoutError

    with (
        pipe,
        patch.dict(os.environ, {"REELS_HOME": str(root)}),
        patch("socket.socket", side_effect=AssertionError("Доступ к сети")),
        patch.object(Telegram, "send", side_effect=wait),
        redirect_stdout(StringIO()),
    ):
        sender("run", send=True, delivery_id=1, trial="test")


class SenderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.data = self.root / "trials" / "test"
        self.data.mkdir(parents=True)
        self.path = self.data / "reels.sqlite3"
        self.settings = Settings(TOKEN, OWNER, "test")
        self.settings.save(self.root / "telegram.json")
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.root)}))
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Доступ к сети")))
        with open_database(self.path) as db:
            show(db)
            show(db, 2, "Other")

    def cli(self, *args: str, blocked: bool = False) -> str:
        with (
            patch.object(sys, "argv", ["reels", "sender", *args]),
            redirect_stdout(StringIO()) as output,
            redirect_stderr(StringIO()) as error,
        ):
            if blocked:
                with self.assertRaises(SystemExit) as caught:
                    main()
                self.assertEqual(caught.exception.code, 3)
            else:
                main()
        text = output.getvalue() + error.getvalue()
        self.assertNotIn(TOKEN, text)
        self.assertNotIn(str(OWNER), text)
        return text

    def test_isolated_demo_reopens_database_without_real_settings_or_home(self) -> None:
        home = self.root / "empty"
        result = subprocess.run(
            [sys.executable, "-I", "-m", "reels", "sender", "demo"],
            env={"REELS_HOME": str(home)},
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertFalse(home.exists())
        self.assertEqual(result.stderr, "")
        data = json.loads(result.stdout)
        self.assertTrue(data["same_delivery"])
        self.assertEqual((data["deliveries"], data["calls"], data["state"]), (1, 1, "unknown"))

    def test_cli_sends_only_exact_approved_card_and_never_resends_on_restart(self) -> None:
        receipt = {"message_id": 700, "chat": {"id": OWNER, "type": "private"}}
        with patch.object(Telegram, "_post", return_value=receipt) as post:
            self.assertIn("Показ 1", self.cli("list"))
            for number in ("1", "2"):
                self.cli("enqueue", "--show", number, "--reason", "Одобрено вручную")
            self.assertIn("Одобрено вручную", self.cli("preview", "--id", "1"))
            for extra in (
                ["--send"],
                ["--send", "--id", "0"],
                ["--send", "--id", "1", "--all"],
                ["--id", "1"],
                ["--se", "--id", "1"],
                ["--send", "--id", "1", "--trial", "other"],
                ["--send", "--id", "1", "--trial", "test", "--chat", "2"],
            ):
                with self.subTest(extra=extra), self.assertRaises(SystemExit):
                    self.cli("run", *extra)
            post.assert_not_called()
            args = ("run", "--id", "1", "--trial", "test", "--send")
            self.assertIn("sent", self.cli(*args))
            self.cli("enqueue", "--show", "1", "--reason", "Вторая причина")
            self.assertIn("не отправлен", self.cli(*args))
            post.assert_called_once()
            method, body = post.call_args.args
            self.assertEqual(method, "sendMessage")
            self.assertEqual(body["chat_id"], OWNER)
            self.assertIn("Одобрено вручную", body["text"])
            self.assertNotIn("parse_mode", body)
            self.assertTrue(body["link_preview_options"]["is_disabled"])
            rows = body["reply_markup"]["inline_keyboard"]
            self.assertEqual(len(rows), 2)
            self.assertEqual(
                rows[0],
                [{"text": "Открыть Reel", "url": "https://www.instagram.com/reel/Demo_01x/"}],
            )
            self.assertEqual([b["text"] for b in rows[1]], ["Подходит", "Мимо", "Не уверен"])
            for button in rows[1]:
                self.assertLessEqual(len(button["callback_data"].encode()), 64)
        with open_database(self.path) as db:
            box = Outbox(db, OWNER)
            self.assertEqual(box.get(1).message_id, 700)
            self.assertEqual(box.get(2).state, "pending")
            self.assertEqual(box.get(1).text, body["text"])
            self.assertEqual(db.execute("SELECT COUNT(*) FROM delivery_attempts").fetchone()[0], 1)
        self.assertFalse((self.root / "reels.sqlite3").exists())
        self.assertNotIn(TOKEN.encode(), self.path.read_bytes())

    def test_ambiguous_network_results_stay_unknown_after_another_run(self) -> None:
        for index, (status, content) in enumerate(
            (
                (200, b'{"ok":true,"result":{}}'),
                (200, b'{"ok":true,"result":{"message_id":true}}'),
                (200, b'{"ok":true,"result":{"message_id":123,"chat":{"type":"private","id":9}}}'),
                (200, b'{"ok":true,"result":{"message_id":0}}'),
                (200, b'{"ok":true,"error_code":429}'),
                (408, b'{"ok":false,"error_code":408}'),
                (429, b'{"ok":false,"error_code":429,"result":{"message_id":125}}'),
                (429, b'{"ok":false,"error_code":429,"parameters":{"retry_after":-1}}'),
                (502, b'{"ok":false,"error_code":429}'),
                (302, b"redirect"),
                (200, b"incomplete"),
                (0, b""),
            ),
            3,
        ):
            with (
                self.subTest(index=index),
                open_database(self.path) as db,
                patch("reels.adapters.telegram.api.HTTPSConnection") as https,
            ):
                show(db, index, f"Reel{index}")
                box = Outbox(db, OWNER)
                card = box.enqueue(index, "Тест")
                conn = https.return_value
                response = conn.getresponse.return_value.__enter__.return_value
                response.status = status
                response.read.return_value = content
                if not status:
                    conn.getresponse.side_effect = TimeoutError(TOKEN)
                args = ("run", "--send", "--trial", "test", "--id", str(card.id))
                self.assertIn("unknown", self.cli(*args, blocked=True))
                self.cli(*args, blocked=True)
                conn.request.assert_called_once()
                self.assertEqual(box.get(card.id).state, "unknown")

    def test_rejected_send_stops_batch_and_requires_manual_retry(self) -> None:
        for number in ("1", "2"):
            self.cli("enqueue", "--show", number, "--reason", "Тест")
        with patch("reels.adapters.telegram.api.HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value.__enter__.return_value
            response.status = 403
            response.read.return_value = b'{"ok":false,"error_code":403}'
            self.assertIn(
                "failed", self.cli("run", "--send", "--trial", "test", "--all", blocked=True)
            )
            https.return_value.request.assert_called_once()
        with open_database(self.path) as db:
            box = Outbox(db, OWNER)
            self.assertEqual(box.get(2).state, "pending")
            key = box.to_review()[0].key
            self.assertIn(f"reels sender review retry {key}", self.cli("review"))
            self.assertIn("Повтор разрешён", self.cli("review", "retry", key))
            self.assertEqual(box.get(1).state, "pending")
            with (
                patch.object(Telegram, "send", side_effect=[44, 45]) as sent,
                patch("reels.runtime.sender.sleep"),
            ):
                self.cli("run", "--send", "--trial", "test", "--all")
                self.assertEqual(sent.call_count, 2)
                self.assertEqual([box.get(i).state for i in (1, 2)], ["sent", "sent"])

    def test_retry_after_survives_restart_and_holds_other_ready_cards(self) -> None:
        for number in ("1", "2"):
            self.cli("enqueue", "--show", number, "--reason", "Тест")
        with patch("reels.adapters.telegram.api.HTTPSConnection") as https:
            response = https.return_value.getresponse.return_value.__enter__.return_value
            response.status = 429
            response.read.return_value = (
                b'{"ok":false,"error_code":429,"parameters":{"retry_after":60}}'
            )
            for args in (("--id", "1"), ("--id", "2"), ("--all",)):
                text = self.cli("run", "--send", "--trial", "test", *args, blocked=True)
                self.assertIn("Лимит Telegram", text)
            https.return_value.request.assert_called_once()
        with open_database(self.path) as db:
            box = Outbox(db, OWNER)
            self.assertIsNotNone(box.blocked_until_ms())
            self.assertEqual([box.get(i).attempts for i in (1, 2)], [1, 0])

    def test_review_only_in_private_chat_and_lost_reply_keeps_decision(self) -> None:
        with open_database(self.path) as db:
            box = Outbox(db, OWNER)
            box.enqueue(1, "Тест")
            pending = box.claim()
            assert pending
            box.finish(pending, "unknown")
            key = box.to_review()[0].key
            cmd = f"/review retry {key}"
            batch = [
                message(1, cmd, user=2),
                message(2, cmd, forward_origin={}),
                message(3, cmd, chat={"type": "group", "id": OWNER}),
                message(4, "/review@someone_else retry " + key),
                message(5, "/review@SAMPLE_BOT"),
                message(6, "/review retry invalid"),
                message(7, "/review sent " + key),
            ]
            with (
                patch.object(Telegram, "_post", return_value=batch),
                patch.object(Telegram, "send", side_effect=[4, 5, TemporaryError()]) as send,
                redirect_stdout(StringIO()) as log,
                redirect_stderr(StringIO()) as errors,
            ):
                for _ in range(2):
                    poll(db, Telegram(TOKEN), self.settings, 123, NAME, self.data)
                self.assertEqual(send.call_count, 3)
                self.assertIn(cmd, send.call_args_list[0].args[1])
                self.assertTrue(all(call.args[0] == OWNER for call in send.call_args_list))
                self.assertIn("не подтверждён", errors.getvalue())
                self.assertNotIn(key, log.getvalue() + errors.getvalue())
                self.assertTrue(box.get(1).confirmed_by_owner)
                self.assertEqual(next_offset(db, 123), 8)
                self.assertEqual(box.to_review(), [])

    def test_sender_crash_cannot_block_bot_or_trigger_a_second_request(self) -> None:
        self.cli("enqueue", "--show", "1", "--reason", "Тест")
        ctx = get_context("spawn")
        parent, child = ctx.Pipe(duplex=False)
        worker = ctx.Process(target=_blocked_sender, args=(self.root, child))
        worker.start()
        child.close()
        try:
            self.assertTrue(parent.poll(15), "Отправитель не дошёл до сетевого вызова")
            self.assertEqual(parent.recv(), "sending")
            for args in (("recover",), ("run", "--send", "--id", "1", "--trial", "test")):
                with self.assertRaises(SystemExit):
                    self.cli(*args)
            with (
                open_database(self.path) as db,
                patch.object(
                    Telegram,
                    "updates",
                    return_value=[
                        Update(1, OWNER, "/status"),
                        Update(2, OWNER, "/pause"),
                        Update(3, OWNER, "/resume"),
                    ],
                ),
                patch.object(Telegram, "send") as replies,
                redirect_stdout(StringIO()),
            ):
                poll(db, Telegram(TOKEN), self.settings, 123, NAME, self.data)
                self.assertEqual(replies.call_count, 3)
                self.assertIn("Отправляется — 1", replies.call_args_list[0].args[1])
                self.assertTrue(collection_enabled(db))
                self.assertEqual(Outbox(db, OWNER).get(1).state, "sending")
        finally:
            if worker.is_alive():
                worker.kill()
            worker.join(10)
            parent.close()
            self.assertIsNotNone(worker.exitcode)
            self.assertNotEqual(worker.exitcode, 0)
            worker.close()
        with patch.object(Telegram, "send") as send:
            self.assertIn(
                "unknown", self.cli("run", "--send", "--id", "1", "--trial", "test", blocked=True)
            )
            self.assertIn("остановился", self.cli("review"))
            self.assertIn("— 0", self.cli("recover"))
            send.assert_not_called()
        with open_database(self.path) as db:
            box = Outbox(db, OWNER)
            self.assertEqual((box.get(1).state, box.get(1).attempts), ("unknown", 1))
