import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.storage import save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import Sample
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

    def test_storage_demo_is_isolated_from_permanent_database(self) -> None:
        with TemporaryDirectory() as workdir:
            root = Path(workdir) / "data"

            def storage(action: str) -> dict[str, object]:
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "reels", "storage", action],
                    env={"REELS_HOME": str(root)},
                    cwd=workdir,
                    check=True,
                    capture_output=True,
                    encoding="utf-8",
                    timeout=10,
                )
                self.assertEqual(result.stderr, "")
                data: dict[str, object] = json.loads(result.stdout)
                return data

            demo = storage("demo")
            self.assertFalse(root.exists())
            self.assertEqual(demo["publications"], 1)
            self.assertEqual(demo["shows"], 2)
            self.assertEqual(demo["authors"], ["demo_author", "demo_coauthor"])
            self.assertEqual(demo["replay"], "unchanged")
            rows = demo["history"]
            assert isinstance(rows, list)
            self.assertIsNone(rows[0]["likes"])
            self.assertEqual(rows[0]["comments"], 0)
            self.assertEqual([row["views_source"] for row in rows], ["feed", "profile"])
            self.assertNotEqual(rows[1]["observed_at"], rows[1]["views_at"])

            empty = storage("init")
            self.assertEqual(empty["schema_version"], 11)
            self.assertEqual(empty["shows"], 0)
            database = root / "reels.sqlite3"
            self.assertEqual(list(root.iterdir()), [database])
            with open_database(database) as db:
                obs = synthetic_observation()
                save_sample(db, obs.session_id, Sample(1, obs, None))
            self.assertEqual(storage("demo"), demo)
            self.assertEqual(storage("init")["shows"], 1)

    def test_storage_init_refuses_repository_and_foreign_file(self) -> None:
        with TemporaryDirectory() as workdir:
            root = Path(workdir)
            repo = root / "repo"
            (repo / ".git").mkdir(parents=True)
            database = root / "reels.sqlite3"
            database.write_bytes(b"not a database")
            for path in (root, repo / "local", Path("relative")):
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "reels", "storage", "init"],
                    env={"REELS_HOME": str(path)},
                    cwd=workdir,
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertNotIn(b"Traceback", result.stderr)
            self.assertEqual(database.read_bytes(), b"not a database")
            self.assertFalse((repo / "local").exists())
            self.assertFalse((root / "relative").exists())

    def test_jobs_demo_uses_only_temporary_database(self) -> None:
        with TemporaryDirectory() as workdir:
            result = subprocess.run(
                [sys.executable, "-I", "-m", "reels", "jobs", "demo"],
                cwd=workdir,
                env={"REELS_HOME": str(Path(workdir) / "data")},
                check=True,
                capture_output=True,
                encoding="utf-8",
                timeout=10,
            )
            self.assertEqual(list(Path(workdir).iterdir()), [])
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            json.loads(result.stdout),
            {
                "mode": "jobs-demo",
                "schema_version": 11,
                "same_job": True,
                "attempts": 2,
                "state": "done",
                "result_id": "frames-2",
                "late_rejected": True,
                "next_stage": "judge",
                "next_state": "pending",
            },
        )

    def test_unknown_command_does_not_run_demo(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", "-m", "reels", "unknown"],
            env={},
            capture_output=True,
            timeout=10,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")

    def test_collection_rejects_bad_limits_and_links_before_opening_browser(self) -> None:
        for arguments in (
            ["--count", "51"],
            ["--queue-limit", "0"],
            ["--clip-seconds", "-1"],
            ["--clip-seconds", "91"],
            ["--link", "/reels/audio/123/"],
            ["--link", "https://foreign.invalid/reel/Ab11/"],
            ["--link", "/reel/Ab11/", "--count", "2"],
        ):
            with self.subTest(arguments=arguments), TemporaryDirectory() as work:
                root = Path(work) / "data"
                result = subprocess.run(
                    [sys.executable, "-I", "-m", "reels", "collect", *arguments],
                    env={"REELS_HOME": str(root)},
                    capture_output=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 2)
                self.assertEqual(result.stdout, b"")
                self.assertNotIn(b"Ab11", result.stderr)
                self.assertFalse(root.exists())

    def test_verify_does_not_create_database_without_collection(self) -> None:
        with TemporaryDirectory() as work:
            result = subprocess.run(
                [sys.executable, "-I", "-m", "reels", "storage", "verify", "--trial", "offline"],
                env={"REELS_HOME": work},
                capture_output=True,
                timeout=10,
            )
            self.assertEqual(result.returncode, 1)
            self.assertEqual(list(Path(work).iterdir()), [])
            self.assertNotIn(b"Traceback", result.stderr)
