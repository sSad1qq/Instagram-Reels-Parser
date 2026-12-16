import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.runtime.cli import main


class CliTests(unittest.TestCase):
    def test_demo_cannot_depend_on_network_or_external_programs(self) -> None:
        with (
            patch.object(sys, "argv", ["reels", "demo"]),
            patch("socket.socket", side_effect=AssertionError("Попытка открыть сокет")),
            patch("socket.getaddrinfo", side_effect=AssertionError("Попытка запроса DNS")),
            patch("subprocess.Popen", side_effect=AssertionError("Запуск внешней программы")),
            redirect_stdout(StringIO()) as output,
        ):
            main()
        self.assertEqual(json.loads(output.getvalue())["mode"], "demo")

    def test_installed_demo_is_reproducible_without_credentials(self) -> None:
        with TemporaryDirectory() as workdir:
            results = [
                subprocess.run(
                    [*command, "demo"],
                    cwd=workdir,
                    env={},
                    check=True,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=10,
                )
                for command in (
                    [sys.executable, "-I", "-m", "reels"],
                    [str(Path(sys.executable).with_name("reels"))],
                )
            ]
            self.assertEqual(list(Path(workdir).iterdir()), [])

        module, script = results
        self.assertEqual(module.stderr, "")
        self.assertEqual(script.stderr, "")
        self.assertEqual(module.stdout, script.stdout)
        result = json.loads(module.stdout)
        self.assertEqual(result["mode"], "demo")
        self.assertEqual(result["schema_version"], 1)
        self.assertEqual(
            result["observation"],
            {
                "session_id": "demo",
                "position": 1,
                "observed_at": "2026-01-01T12:00:00+00:00",
                "reel_code": "Demo_01x",
                "source_url": "https://example.invalid/reel/Demo_01x/",
                "authors": ["demo_author", "demo_coauthor"],
                "views": {"raw": "12,5 тыс.", "value": 12500, "rounded": True},
                "likes": None,
                "comments": {"raw": "0", "value": 0, "rounded": False},
            },
        )

    def test_invalid_probe_count_rejected_before_profile_or_browser(self) -> None:
        for count in ("0", "-1", "51", "bad"):
            with TemporaryDirectory() as workdir:
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "reels", "probe", "--count", count],
                    env={"REELS_HOME": str(Path(workdir) / "data")},
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertEqual(list(Path(workdir).iterdir()), [])

    def test_unknown_command_does_not_run_demo(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", "-m", "reels", "collect"],
            env={},
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
