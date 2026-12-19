"""Мастер работает с вымышленными аккаунтами. Сеть и реальные профили не нужны."""

import os
import signal
import subprocess
import sys
import unittest
from contextlib import nullcontext, redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

from reels.adapters.codex.cli import Codex
from reels.adapters.sqlite.database import open_database
from reels.adapters.telegram.api import Telegram, TelegramError, Update
from reels.application.media import ModelUnavailable
from reels.private import is_private, private_mkdir
from reels.runtime.bot import Settings
from reels.runtime.config import Location
from reels.runtime.locks import lock_active, process_lock
from reels.runtime.setup_accounts import codex, codex_home, instagram, telegram

_TOKEN = "123:" + "fake_token_" * 3
_OK = (0, b"Logged in using ChatGPT\n", b"")


class SetupAccountsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.folder / "Профиль Reels"
        private_mkdir(self.root)
        self.loc = Location(self.root, None)
        self.binding = self.root / "telegram.json"
        self.db = self.root / "reels.sqlite3"
        self.enterContext(patch("socket.socket", side_effect=AssertionError("Доступ к сети")))

    def test_chrome_waits_for_manual_exit_then_checks_feed_under_one_lock(self) -> None:
        browser = Mock(BrowserStopped=RuntimeError)
        browser.chromium.return_value = nullcontext(Mock())
        feed = Mock()
        feed.wait_card.return_value.data = {"ready": True}
        calls: list[str] = []

        def login(profile: Path) -> None:
            self.assertTrue(lock_active(self.root / "collector.lock"))
            self.assertEqual(profile, self.root / "chrome")
            profile.mkdir()
            calls.append("login")

        def visit(*_: object) -> None:
            self.assertTrue(lock_active(self.root / "collector.lock"))
            calls.append("check")

        browser.chrome_login.side_effect = login
        browser.open_page.side_effect = visit
        modules = {
            "reels.adapters.instagram.browser": browser,
            "reels.adapters.instagram.feed": feed,
        }
        with patch.dict(sys.modules, modules):
            with self.assertRaisesRegex(ValueError, "Войдите"):
                instagram(self.loc, login=False)
            with (
                process_lock(self.root / "collector.lock"),
                self.assertRaisesRegex(ValueError, "занят"),
            ):
                instagram(self.loc, login=True)
            instagram(self.loc, login=True)
            instagram(self.loc, login=False)
            self.assertEqual(calls, ["login", "check", "check"])
            feed.wait_card.return_value.data = {"ready": False}
            with self.assertRaisesRegex(ValueError, "Reels"):
                instagram(self.loc, login=False)
        self.assertFalse(self.db.exists())
        feed.capture.assert_not_called()

    def test_private_telegram_link_and_existing_binding(self) -> None:
        links: list[str] = []
        output = StringIO()
        with (
            patch("reels.runtime.bot.secrets.token_urlsafe", return_value="PAIR"),
            patch.object(Telegram, "identity", return_value=(123, "test_bot")) as identity,
            patch.object(
                Telegram, "updates", return_value=[Update(42, 44, "/start PAIR")]
            ) as events,
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            telegram(self.loc, _TOKEN, links.append)
            saved = self.binding.read_bytes()
            telegram(self.loc, "", links.append)
            with self.assertRaisesRegex(ValueError, "уже привязан"):
                telegram(self.loc, "other", links.append)
        self.assertEqual(identity.call_count, 2)
        events.assert_called_once()
        self.assertEqual(links, ["https://t.me/test_bot?start=PAIR"])
        self.assertEqual(output.getvalue(), "")
        self.assertEqual(self.binding.read_bytes(), saved)
        self.assertTrue(is_private(self.binding))
        self.assertEqual(Settings.load(self.binding), Settings(_TOKEN, 44, None))
        for private in (_TOKEN, "PAIR"):
            self.assertNotIn(private.encode(), self.db.read_bytes())

    def test_wrong_token_timeout_and_binding_created_during_pairing(self) -> None:
        with (
            patch.object(Telegram, "identity", side_effect=TelegramError(_TOKEN)),
            self.assertRaises(ValueError) as error,
        ):
            telegram(self.loc, _TOKEN, self.fail)
        self.assertNotIn(_TOKEN, str(error.exception))
        self.assertFalse(self.db.exists())
        with (
            patch.object(Telegram, "identity", return_value=(123, "test_bot")),
            patch("reels.runtime.bot.monotonic", side_effect=[0, 301]),
            self.assertRaisesRegex(ValueError, "истёк"),
        ):
            telegram(self.loc, _TOKEN, Mock())
        self.assertFalse(self.binding.exists())
        old = Settings("other", 55, None)
        with (
            patch.object(Telegram, "identity", return_value=(123, "test_bot")),
            patch("reels.runtime.bot.secrets.token_urlsafe", return_value="PAIR"),
            patch.object(Telegram, "updates", return_value=[Update(1, 44, "/start PAIR")]),
            self.assertRaisesRegex(ValueError, "изменилась"),
        ):
            telegram(self.loc, _TOKEN, lambda url: old.save(self.binding))
        self.assertEqual(Settings.load(self.binding), old)

    def test_no_migration_or_binding_while_active(self) -> None:
        with open_database(self.db) as db:
            db.execute("PRAGMA user_version=1")
        before = self.db.read_bytes()
        with patch.object(Telegram, "identity") as identity:
            with self.assertRaisesRegex(ValueError, "версия"):
                telegram(self.loc, _TOKEN, self.fail)
            for name in ("bot.lock", "sender.lock", "runtime-run.lock"):
                with (
                    process_lock(self.root / name),
                    self.assertRaisesRegex(ValueError, "остановите"),
                ):
                    telegram(self.loc, _TOKEN, self.fail)
        identity.assert_not_called()
        self.assertEqual(before, self.db.read_bytes())
        self.assertFalse(self.binding.exists())


@unittest.skipIf(os.name == "nt", "Для заглушки нужен /bin/sh. Windows проверяется отдельно.")
class SetupCodexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.folder / "Reels data"
        private_mkdir(self.root)
        self.loc = Location(self.root, None)
        self.global_home = self.folder / "global"
        self.global_home.mkdir()
        (self.global_home / "auth.json").write_text("global")
        env = {"CODEX_HOME": str(self.global_home), "OPENAI_API_KEY": "fake"}
        self.enterContext(patch.dict(os.environ, env))
        self.cli = self.folder / "fake codex"
        self.cli.write_text(
            "#!/bin/sh\n"
            "set -eu\n"
            'test "$#" -eq 1 && test "$1" = login || exit 1\n'
            'test "$HOME" = "$CODEX_HOME"\n'
            'test "$PWD" = "$CODEX_HOME"\n'
            'test -z "${OPENAI_API_KEY-}"\n'
            "grep -q 'cli_auth_credentials_store = \"file\"' config.toml\n"
            "grep -q 'forced_login_method = \"chatgpt\"' config.toml\n"
            "echo hidden > codex-login.log\n"
            "echo hidden >&2\n"
            "echo fake-login > auth.json\n"
        )
        self.cli.chmod(0o700)
        self.enterContext(patch("shutil.which", return_value=str(self.cli)))
        self.check = self.enterContext(patch("reels.adapters.codex.cli._run", return_value=_OK))
        self.media = Mock()
        self.enterContext(patch.dict(sys.modules, {"reels.adapters.media.speech": self.media}))
        self.progress: list[str] = []
        self.home = codex_home(self.loc)
        self.marker = self.root / "codex.linked"

    def test_login_isolated_from_global_account_and_recheck_uses_saved_profile(self) -> None:
        with self.assertRaisesRegex(ValueError, "Войдите"):
            codex(self.loc, login=False, progress=self.progress.append)
        self.check.assert_not_called()
        self.assertFalse(self.home.exists())
        codex(self.loc, login=True, progress=self.progress.append)
        self.assertEqual(self.check.call_count, 2)
        stage = self.check.call_args_list[0].kwargs["home"]
        self.assertFalse(stage.exists())
        self.assertEqual(self.check.call_args_list[1].kwargs["home"], self.home)
        self.assertEqual(self.home.stat().st_mode & 0o777, 0o700)
        for path in (self.home / "config.toml", self.home / "auth.json", self.marker):
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertFalse((self.home / "codex-login.log").exists())
        self.assertEqual(self.home.parent, self.root.parent)
        self.assertEqual(Codex(self.root).home, self.home)
        self.assertEqual(os.environ["CODEX_HOME"], str(self.global_home))
        self.assertEqual((self.global_home / "auth.json").read_text(), "global")
        self.assertNotIn("hidden", " ".join(self.progress))
        self.cli.unlink()
        codex(self.loc, login=False, progress=self.progress.append)
        self.assertEqual(self.check.call_count, 3)
        self.assertEqual(self.media.model_path.call_count, 2)

    def test_cancelled_and_failed_relogin_keep_existing_credentials(self) -> None:
        codex(self.loc, login=True, progress=self.progress.append)
        auth = self.home / "auth.json"
        auth.write_text("before")
        self.check.side_effect = [_OK, (1, b"", b"failure details")]
        with self.assertRaisesRegex(ValueError, "Войдите") as err:
            codex(self.loc, login=True, progress=self.progress.append)
        self.assertNotIn("failure details", str(err.exception))
        self.assertEqual(auth.read_text(), "before")
        self.cli.write_text("#!/bin/sh\nexit 1\n")
        with self.assertRaisesRegex(ValueError, "Войдите"):
            codex(self.loc, login=True, progress=self.progress.append)
        self.assertEqual(auth.read_text(), "before")
        self.assertEqual((self.global_home / "auth.json").read_text(), "global")
        self.assertEqual(list(self.folder.glob(".reels-login-*")), [])
        self.media.model_path.assert_called_once()

    def test_missing_cli_conflicting_home_and_busy_locks(self) -> None:
        with patch("shutil.which", return_value=None), self.assertRaisesRegex(ValueError, "CLI"):
            codex(self.loc, login=True, progress=self.progress.append)
        with (
            process_lock(self.root / "judge.lock"),
            self.assertRaisesRegex(ValueError, "остановите"),
        ):
            codex(self.loc, login=True, progress=self.progress.append)
        self.home.symlink_to(self.global_home)
        with self.assertRaisesRegex(ValueError, "ссылк"):
            codex(self.loc, login=True, progress=self.progress.append)
        self.check.assert_not_called()
        self.media.model_path.assert_not_called()

    def test_existing_unrelated_credentials_are_not_overwritten(self) -> None:
        self.home.mkdir(mode=0o700)
        auth = self.home / "auth.json"
        auth.write_text("external")
        auth.chmod(0o600)
        with self.assertRaisesRegex(ValueError, "другим профилем"):
            codex(self.loc, login=True, progress=self.progress.append)
        self.assertEqual(auth.read_text(), "external")
        self.assertFalse(self.marker.exists())
        self.check.assert_not_called()

    def test_login_timeout_stops_the_cli_process_group_and_removes_staging(self) -> None:
        process = MagicMock()
        process.__enter__.return_value = process
        process.wait.side_effect = subprocess.TimeoutExpired("login", 300)
        process.poll.return_value = None
        with (
            patch("subprocess.Popen", return_value=process),
            patch("os.killpg") as kill,
            self.assertRaisesRegex(ValueError, "Войдите"),
        ):
            codex(self.loc, login=True, progress=self.progress.append)
        if sys.platform != "win32":
            kill.assert_called_once_with(process.pid, signal.SIGKILL)
        self.assertEqual(list(self.folder.glob(".reels-login-*")), [])
        self.assertFalse(self.marker.exists())

    def test_speech_download_only_after_verification(self) -> None:
        codex(self.loc, login=True, progress=self.progress.append)
        self.media.model_path.side_effect = ModelUnavailable
        with patch("reels.runtime.setup_accounts._run_private", return_value=True) as download:
            codex(self.loc, login=False, progress=self.progress.append)
        download.assert_called_once()
        self.assertEqual(download.call_args.args[0][-2:], ["media", "download"])
        self.assertIn("484", self.progress[-1])
