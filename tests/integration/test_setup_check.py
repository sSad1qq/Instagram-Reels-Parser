"""Проверки обновления на чистой установке и на временных базах без входа в аккаунты."""

import os
import platform
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.util import find_spec
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.sqlite.database import open_database
from reels.private import make_private, private_mkdir
from reels.runtime import setup_check
from reels.runtime.bot import Settings
from reels.runtime.cli import main
from reels.runtime.config import Location

TOKEN = "1234:" + "A" * 36
OWNER = 88776655
TRIAL = "private_trial"


class InstallationCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        make_private(self.home, directory=True)
        self.root = self.home / "Папка данных"
        self.env = {"HOME": str(self.home), "REELS_HOME": str(self.root), "HF_HUB_OFFLINE": "1"}
        if os.name == "nt":
            self.env.update(
                SYSTEMROOT=os.environ["SystemRoot"],
                USERPROFILE=str(self.home),
                LOCALAPPDATA=str(self.home),
                PATH=os.environ["PATH"],
                TEMP=str(self.home),
            )
        self.enterContext(patch.dict(os.environ, self.env, clear=True))
        self.modules = self.enterContext(patch.object(setup_check, "import_module"))
        self.serve = self.enterContext(patch("reels.runtime.setup_web.serve"))
        self.network = self.enterContext(patch("socket.socket", side_effect=AssertionError))

    def check(self, expected: int = 0) -> str:
        out = StringIO()
        with (
            patch.object(sys, "argv", ["reels", "setup", "--check-installation"]),
            redirect_stderr(out),
            redirect_stdout(out),
            patch("subprocess.Popen", side_effect=AssertionError) as spawn,
        ):
            try:
                main()
            except SystemExit as exc:
                self.assertEqual(exc.code, expected)
            else:
                self.assertEqual(expected, 0)
        self.serve.assert_not_called()
        self.network.assert_not_called()
        spawn.assert_not_called()
        text = out.getvalue()
        self.assertEqual(len(text.splitlines()), 1)
        for private in (str(self.home), TOKEN, TRIAL, str(OWNER), "Traceback"):
            self.assertNotIn(private, text)
        return text

    def snapshot(self) -> dict[Path, tuple[bytes, int]]:
        return {
            p: (p.read_bytes(), p.stat().st_mtime_ns) for p in self.root.rglob("*") if p.is_file()
        }

    def test_real_environment_without_accounts_or_preexisting_data(self) -> None:
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-I", "-m", "reels", "setup", "--check-installation"],
            env=self.env,
            cwd=self.home,
            timeout=30,
            capture_output=True,
            encoding="utf-8",
        )
        packages = ["playwright", "numpy", "av", "PIL"]
        if sys.platform == "win32" or (sys.platform == "darwin" and platform.machine() == "arm64"):
            packages.append("faster_whisper")
        installed = all(find_spec(name) for name in packages)
        self.assertEqual(result.returncode, 0 if installed else 1, result.stderr)
        self.assertNotIn(str(self.home), result.stdout + result.stderr)
        self.assertFalse(self.root.exists())

    def test_intel_without_speech_and_no_data_directory(self) -> None:
        with patch("sys.platform", "darwin"), patch("platform.machine", return_value="x86_64"):
            self.assertIn("готов", self.check())
        self.assertEqual(
            [call.args[0] for call in self.modules.call_args_list],
            ["reels.adapters.instagram.collector", "reels.adapters.media.features"],
        )
        self.assertFalse(self.root.exists())

    def test_broken_environment_does_not_disclose_dependency_errors(self) -> None:
        def broken(module: str) -> None:
            print(self.home, file=sys.stderr)
            raise ImportError(TOKEN)

        self.modules.side_effect = broken
        self.assertIn("Playwright", self.check(1))
        with patch.object(setup_check, "files", return_value=self.home):
            self.assertIn("мастер", self.check(1))
        self.assertFalse(self.root.exists())

    def test_missing_speech_library_on_apple_silicon(self) -> None:
        self.modules.side_effect = [None, None, ImportError(TOKEN)]
        with patch("sys.platform", "darwin"), patch("platform.machine", return_value="arm64"):
            self.assertIn("распознавания речи", self.check(1))
        self.assertFalse(self.root.exists())

    def test_bound_trial_is_read_only_even_when_other_database_is_incompatible(self) -> None:
        loc = Location.current(TRIAL, create=True)
        loc.initialize()
        Settings(TOKEN, OWNER, TRIAL).save(self.root / "telegram.json")
        (self.root / "reels.sqlite3").write_bytes(b"other database")
        before = self.snapshot()
        self.check()
        self.assertEqual(self.snapshot(), before)
        with open_database(loc.database) as db:
            db.execute("PRAGMA user_version=1")
        before = self.snapshot()
        self.assertIn("база", self.check(1))
        self.assertEqual(self.snapshot(), before)

    def test_schedule_without_database_and_invalid_settings(self) -> None:
        private_mkdir(self.root)
        schedule = self.root / "runtime.toml"
        schedule.touch()
        make_private(schedule)
        schedule.write_text("session_size = 3\n", encoding="utf-8")
        self.check()
        schedule.write_text(f'timezone = "{TOKEN}"\n', encoding="utf-8")
        self.assertIn("расписания", self.check(1))
        self.assertFalse((self.root / "reels.sqlite3").exists())

    def test_recovery_hold_remains_in_place(self) -> None:
        private_mkdir(self.root)
        with open_database(self.root / "reels.sqlite3") as db:
            db.execute("INSERT INTO recovery_hold VALUES(1, '2026', 12, NULL, NULL)")
        before = self.snapshot()
        self.assertIn("сверки", self.check(1))
        self.assertEqual(self.snapshot(), before)

    def test_broken_binding_cannot_create_a_new_database(self) -> None:
        private_mkdir(self.root)
        binding = self.root / "telegram.json"
        Settings(TOKEN, OWNER, TRIAL).save(binding)
        self.assertIn("база", self.check(1))
        binding.write_text(TOKEN, encoding="utf-8")
        self.assertIn("Telegram", self.check(1))
        self.assertEqual(list(self.root.iterdir()), [binding])
