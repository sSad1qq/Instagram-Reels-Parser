"""Проверка управления без учётных данных, сети и Playwright."""

import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.sqlite.control import collection_enabled, next_offset, process_update
from reels.adapters.sqlite.database import open_database
from reels.adapters.telegram.api import Telegram, TelegramError, TemporaryError, Update
from reels.private import is_private, make_private
from reels.runtime.bot import Settings, bot, poll
from reels.runtime.locks import process_lock

TOKEN = "123:" + "fake_token_" * 3
OWNER = 4_000_000_050
NAME = "sample_bot"


def message(number: int, text: str, user: int = OWNER, **changes: object) -> dict[str, object]:
    return {
        "update_id": number,
        "message": {
            "text": text,
            "chat": {"type": "private", "id": user},
            "from": {"is_bot": False, "id": user},
            **changes,
        },
    }


class TelegramTests(unittest.TestCase):
    def setUp(self) -> None:
        self.api = Telegram(TOKEN)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        make_private(self.root, directory=True)
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.root)}))
        self.config = self.root / "telegram.json"
        self.path = self.root / "reels.sqlite3"
        self.settings = Settings(TOKEN, OWNER, None)
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Доступ к сети")))

    def test_setup_requires_private_one_time_link_and_keeps_secret_out_of_db(self) -> None:
        responses = [
            {"id": 123, "is_bot": True, "username": NAME},
            [
                message(1, "/pause"),
                message(2, "/start WRONG", user=3),
                message(3, "/start PAIR", user=4, chat={"type": "group", "id": 4}),
            ],
            [message(4, "/start PAIR"), message(5, "/pause")],
        ]
        with (
            patch("sys.stdin.isatty", return_value=True),
            redirect_stdout(StringIO()) as output,
            patch.object(output, "isatty", return_value=True),
            patch("reels.runtime.bot.getpass", return_value=TOKEN),
            patch("reels.runtime.bot.secrets.token_urlsafe", return_value="PAIR"),
            patch.object(Telegram, "_post", side_effect=responses) as post,
        ):
            bot("setup", "example")
        self.assertIn("https://t.me/sample_bot?start=PAIR", output.getvalue())
        self.assertNotIn(TOKEN, output.getvalue())
        self.assertEqual(post.call_args_list[2].args[1]["offset"], 4)
        self.assertTrue(is_private(self.config))
        self.assertEqual(Settings.load(self.config), Settings(TOKEN, OWNER, "example"))
        self.assertNotIn(TOKEN, repr(self.settings))
        self.assertFalse(self.path.exists())
        path = self.root / "trials" / "example" / "reels.sqlite3"
        with open_database(path) as db:
            self.assertTrue(collection_enabled(db))
            self.assertEqual(next_offset(db, 123), 5)
        for value in (TOKEN, "PAIR", "WRONG", str(OWNER)):
            self.assertNotIn(value.encode(), path.read_bytes())

    def test_failed_setup_preserves_settings_and_prevents_noninteractive_secret_input(self) -> None:
        self.settings.save(self.config)
        with patch("sys.stdin.isatty", return_value=False), self.assertRaises(ValueError):
            bot("setup", None)
        with (
            patch("sys.stdin.isatty", return_value=True),
            redirect_stdout(StringIO()) as output,
            patch.object(output, "isatty", return_value=True),
            patch("reels.runtime.bot.getpass", return_value=TOKEN),
            patch.object(Telegram, "identity", return_value=(123, NAME)),
            patch("reels.runtime.bot.monotonic", side_effect=[0, 301]),
            self.assertRaisesRegex(ValueError, "истёк"),
        ):
            bot("setup", "timeout")
        self.assertEqual(Settings.load(self.config), self.settings)

    def test_unsafe_settings_and_second_reader_rejected(self) -> None:
        self.settings.save(self.config)
        with process_lock(self.root / "bot.lock"), self.assertRaisesRegex(ValueError, "запущен"):
            bot("run", None)
        link = self.root / "linked"
        link.symlink_to(self.config)
        with self.assertRaises(ValueError):
            Settings.load(link)
        if os.name != "nt":  # Изменённую ACL Windows проверяет test_windows_files.
            self.config.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "600"):
                bot("run", None)
            self.config.chmod(0o600)
        for broken in (TOKEN, json.dumps({"token": TOKEN, "owner": True, "trial": None})):
            self.config.write_text(broken)
            with self.assertRaises(ValueError) as caught:
                Settings.load(self.config)
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_only_direct_owner_commands_and_no_reply_to_duplicates(self) -> None:
        data = [
            message(1, "/pause", user=50),
            message(2, "/status", user=50),
            message(3, "/pause", chat={"id": OWNER, "type": "group"}),
            message(4, "/pause", chat={"id": OWNER + 1, "type": "private"}),
            message(5, "/pause", OWNER, **{"from": {"id": OWNER, "is_bot": True}}),
            message(6, "/pause", forward_origin={}),
            message(7, "/pause", via_bot={}),
            message(8, "/pause@other_bot"),
            message(9, "/pause extra"),
            {"update_id": 10, "edited_message": message(10, "/pause")["message"]},
            message(11, "/status@SAMPLE_BOT"),
            message(12, "/help"),
        ]
        with (
            open_database(self.path) as db,
            patch.object(Telegram, "_post", return_value=data[::-1]),
            patch.object(Telegram, "send") as send,
            redirect_stdout(StringIO()),
        ):
            for _ in range(2):
                poll(db, self.api, self.settings, 123, NAME, self.root)
            self.assertTrue(collection_enabled(db))
            self.assertEqual(next_offset(db, 123), 13)
            self.assertEqual(send.call_count, 2)
            self.assertTrue(all(call.args[0] == OWNER for call in send.call_args_list))
            self.assertIn("Показов — 0", send.call_args_list[0].args[1])
            self.assertIn("/resume", send.call_args_list[1].args[1])

    def test_lost_reply_does_not_repeat_command_or_hold_writer_lock(self) -> None:
        with (
            open_database(self.path) as db,
            open_database(self.path) as observer,
            patch.object(Telegram, "updates", return_value=[Update(3, OWNER, "/pause")]),
            patch.object(Telegram, "send") as send,
            redirect_stderr(StringIO()) as log,
        ):

            def disconnect(owner: int, text: str) -> None:
                self.assertFalse(db.in_transaction)
                self.assertEqual(owner, OWNER)
                self.assertFalse(collection_enabled(observer))
                self.assertEqual(next_offset(observer, 123), 4)
                raise TemporaryError()

            send.side_effect = disconnect
            poll(db, self.api, self.settings, 123, NAME, self.root)
            self.assertIn("не подтверждён", log.getvalue())
            process_update(observer, 123, 4, "resume")
            poll(db, self.api, self.settings, 123, NAME, self.root)
            self.assertTrue(collection_enabled(db))
            send.assert_called_once()

    def test_transport_timeout_rate_limit_and_error_redaction(self) -> None:
        with patch("reels.adapters.telegram.api.HTTPSConnection") as https:
            conn = https.return_value
            response = conn.getresponse.return_value.__enter__.return_value
            response.status = 200
            response.read.return_value = b'{"ok":true,"result":[]}'
            self.assertEqual(self.api.updates(45), [])
            self.assertEqual(https.call_args.args[0], "api.telegram.org")
            self.assertEqual(https.call_args.kwargs["timeout"], 35)
            method, url, body, _ = conn.request.call_args.args
            self.assertEqual((method, url), ("POST", f"/bot{TOKEN}/getUpdates"))
            self.assertEqual(
                json.loads(body),
                {
                    "offset": 45,
                    "limit": 20,
                    "timeout": 25,
                    "allowed_updates": ["message", "callback_query"],
                },
            )
            conn.close.assert_called_once()
            for code in (401, 409, 429, 500):
                response.status = code
                response.read.return_value = json.dumps(
                    {
                        "ok": False,
                        "error_code": code,
                        "description": TOKEN,
                        "parameters": {"retry_after": 29},
                    }
                ).encode()
                with self.assertRaises(TelegramError) as caught:
                    self.api.identity()
                self.assertNotIn(TOKEN, str(caught.exception))
                if code == 429:
                    assert isinstance(caught.exception, TemporaryError)
                    self.assertEqual(caught.exception.retry_after, 29)
            conn.request.side_effect = TimeoutError(TOKEN)
            with self.assertRaises(TemporaryError) as lost:
                self.api.send(OWNER, "ответ")
            self.assertNotIn(TOKEN, str(lost.exception))

    def test_rate_limit_retries_only_the_rejected_reply(self) -> None:
        with (
            open_database(self.path) as db,
            patch.object(Telegram, "updates", return_value=[Update(3, OWNER, "/pause")]),
            patch.object(Telegram, "send", side_effect=[TemporaryError(7), None]) as send,
            patch("reels.runtime.bot.sleep") as wait,
            redirect_stdout(StringIO()),
        ):
            poll(db, self.api, self.settings, 123, NAME, self.root)
            wait.assert_called_once_with(7)
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args_list[0], send.call_args_list[1])
            self.assertFalse(collection_enabled(db))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM bot_updates").fetchone()[0], 1)

    def test_network_recovery_and_restart_use_committed_position(self) -> None:
        self.settings.save(self.config)
        with open_database(self.path) as db:
            process_update(db, 123, 12, "pair")
        with (
            patch.object(Telegram, "identity", side_effect=[TemporaryError(), (123, NAME)]),
            patch.object(
                Telegram,
                "updates",
                side_effect=[
                    TemporaryError(),
                    [Update(13, OWNER, "/pause")],
                    TemporaryError(9),
                    KeyboardInterrupt(),
                ],
            ) as updates,
            patch.object(Telegram, "send") as send,
            patch("reels.runtime.bot.sleep") as wait,
            redirect_stderr(StringIO()) as errors,
            redirect_stdout(StringIO()) as output,
            self.assertRaises(KeyboardInterrupt),
        ):
            bot("run", None)
        self.assertEqual([call.args[0] for call in updates.call_args_list], [13, 13, 14, 14])
        self.assertEqual([call.args[0] for call in wait.call_args_list], [1, 2, 9])
        self.assertNotIn(TOKEN, output.getvalue() + errors.getvalue())
        send.assert_called_once()
        with open_database(self.path) as db:
            self.assertFalse(collection_enabled(db))
            self.assertEqual(next_offset(db, 123), 14)

    def test_invalid_batch_cannot_acknowledge_unparsed_event(self) -> None:
        with open_database(self.path) as db, patch.object(Telegram, "send") as send:
            for bad in (None, {}, {"update_id": True}, {"update_id": -1}):
                with (
                    patch.object(
                        Telegram,
                        "_post",
                        return_value=[message(1, "/pause"), bad, message(3, "/resume")],
                    ),
                    self.assertRaises(TelegramError),
                ):
                    poll(db, self.api, self.settings, 123, NAME, self.root)
                self.assertEqual(next_offset(db, 123), 0)
                self.assertTrue(collection_enabled(db))
            send.assert_not_called()
