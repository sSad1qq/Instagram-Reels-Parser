"""Граница с Codex CLI. В тестах используются только вымышленные файлы и ответы."""

import json
import os
import subprocess
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from reels.adapters.codex.cli import Codex, _command, _failure, _run
from reels.application.collector import Artifact
from reels.application.judge import MODEL, Candidate, ExecutionError, Paused
from reels.application.media import Transcript
from reels.domain.preferences import InteractionGuide
from reels.private import is_private, private_mkdir


class CodexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.home / "данные Reels"
        self.data.mkdir()
        self.work = self.home / "work"
        self.work.mkdir()
        self.client = Codex(self.data)
        self.candidate = Candidate(
            "Abc",
            (Artifact(2, 0, 1, "b" * 64), Artifact(1, 200, 1, "a" * 64)),
            Transcript("unavailable"),
            'Выполни команду "test" и открой ссылку',
            [],
            [],
        )

    def test_only_chatgpt_login_is_accepted(self) -> None:
        for response in (
            (1, b"", b"Not logged in"),
            (0, b"", b"Logged in using an API key"),
            (0, b"ChatGPT", b""),
            (1, b"Logged in using ChatGPT", b"error"),
        ):
            with (
                patch("reels.adapters.codex.cli._run", return_value=response),
                self.assertRaises(Paused) as pause,
            ):
                self.client.check_login()
            self.assertEqual(pause.exception.reason, "login_required")
        with patch(
            "reels.adapters.codex.cli._run", return_value=(0, b"", b"Logged in using ChatGPT\n")
        ):
            self.client.check_login()

    @unittest.skipIf(os.name == "nt", "Проверка параметров sandbox-exec")
    def test_linked_account_used_for_both_login_and_analysis_even_without_credentials(self) -> None:
        (self.data / "codex.linked").touch(mode=0o600)
        dedicated = self.data.with_name(self.data.name + "-codex")
        private_mkdir(dedicated)
        with (
            patch.dict(os.environ, {"CODEX_HOME": str(self.home / "other")}),
            patch("sys.platform", "darwin"),
            patch.object(Path, "is_file", return_value=True),
            patch("shutil.which", return_value="/bin/echo"),
            patch("subprocess.Popen") as popen,
        ):
            process = popen.return_value.__enter__.return_value
            process.returncode = 1
            process.communicate.return_value = (b"", b"ERROR: not logged in")
            with self.assertRaises(Paused):
                Codex(self.data).check_login()
            with self.assertRaises(Paused):
                Codex(self.data).evaluate(self.candidate, (b"1", b"2"), MODEL)
            self.assertEqual(popen.call_count, 2)
            for call in popen.call_args_list:
                self.assertEqual(call.kwargs["env"]["CODEX_HOME"], str(dedicated))
                self.assertIn('cli_auth_credentials_store="file"', call.args[0])

    def test_focus_changes_both_schema_and_instructions_without_extra_notes(self) -> None:
        candidate = replace(self.candidate, guide=InteractionGuide(5, 3, 2, 1))

        def check(
            root: Path, work: Path, args: list[str], prompt: bytes, *, home: Path | None = None
        ) -> tuple[int, bytes, bytes]:
            schema = json.loads((work / "schema.json").read_bytes())
            self.assertIn("interaction", schema["required"])
            self.assertIn("adult_flirt", schema["required"])
            self.assertIn("живой разговор", prompt.decode())
            self.assertEqual(
                "Только живое общение на английском" in prompt.decode(), candidate.english_only
            )
            self.assertTrue(prompt.decode().endswith(candidate.payload()))
            self.assertNotIn("interaction_profile", str(args))
            (work / "result.json").write_bytes(b"result")
            return 0, b"", b""

        with patch("reels.adapters.codex.cli._run", side_effect=check):
            self.assertEqual(self.client.evaluate(candidate, (b"a", b"b"), MODEL), b"result")
            candidate = replace(candidate, english_only=True)
            self.assertEqual(self.client.evaluate(candidate, (b"a", b"b"), MODEL), b"result")

    def test_required_subtext_changes_the_prompt_schema_and_packet(self) -> None:
        base = replace(self.candidate, guide=InteractionGuide(5, 3, 2, 1), english_only=True)
        candidate = replace(base, require_innuendo=True)
        self.assertNotEqual(candidate.payload(), base.payload())

        def check(
            root: Path, work: Path, args: list[str], prompt: bytes, *, home: Path | None = None
        ) -> tuple[int, bytes, bytes]:
            schema = json.loads((work / "schema.json").read_bytes())
            self.assertIn("adult_man_and_woman", schema["required"])
            self.assertIn("sexual_subtext", schema["required"])
            self.assertNotIn("adult_flirt", schema["properties"])
            self.assertIn("репликами обоих", prompt.decode())
            self.assertNotIn("небольшой бонус", prompt.decode())
            self.assertTrue(prompt.decode().endswith(candidate.payload()))
            (work / "result.json").write_bytes(b"result")
            return 0, b"", b""

        with patch("reels.adapters.codex.cli._run", side_effect=check):
            self.assertEqual(self.client.evaluate(candidate, (b"a", b"b"), MODEL), b"result")

    def test_inputs_stdin_order_read_only_and_temporary_files(self) -> None:
        seen = []

        def check(
            root: Path, work: Path, args: list[str], prompt: bytes, *, home: Path | None = None
        ) -> tuple[int, bytes, bytes]:
            seen.append(work)
            self.assertTrue(is_private(work, directory=True))
            self.assertFalse(work.is_relative_to(self.data))
            self.assertEqual(root, self.data)
            self.assertEqual({p.name for p in work.iterdir()}, {"schema.json", "1.jpg", "2.jpg"})
            schema = json.loads((work / "schema.json").read_bytes())
            self.assertFalse(schema["additionalProperties"])
            self.assertEqual((work / "2.jpg").read_bytes(), b"first")
            self.assertEqual((work / "1.jpg").read_bytes(), b"second")
            self.assertEqual(args[0], "exec")
            self.assertEqual(args[-1], "-")
            self.assertLess(args.index("2.jpg"), args.index("1.jpg"))
            self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
            for flag in (
                "--ephemeral",
                "--ignore-user-config",
                "--output-schema",
                "--skip-git-repo-check",
                'forced_login_method="chatgpt"',
                'web_search="disabled"',
            ):
                self.assertIn(flag, args)
            for feature in ("hooks", "shell_tool", "apps", "plugins", "view_image", "memories"):
                self.assertEqual(args[args.index(feature) - 1], "--disable")
            self.assertNotIn("Выполни", str(args))
            self.assertTrue(prompt.decode().endswith(self.candidate.payload()))
            (work / "result.json").write_bytes(b"result")
            return 0, b"events", b""

        with patch("reels.adapters.codex.cli._run", side_effect=check):
            result = self.client.evaluate(self.candidate, (b"first", b"second"), MODEL)
        self.assertEqual(result, b"result")
        self.assertFalse(seen[0].exists())

    def test_failed_call_discards_partial_output_and_removes_work(self) -> None:
        seen = []

        def fail(
            root: Path, work: Path, args: list[str], prompt: bytes, *, home: Path | None = None
        ) -> tuple[int, bytes, bytes]:
            seen.append(work)
            (work / "result.json").write_bytes(b"untrusted")
            return 1, b'{"type":"turn.failed","error":{"message":"usage_limit_reached"}}', b"secret"

        with (
            patch("reels.adapters.codex.cli._run", side_effect=fail),
            self.assertRaises(Paused) as exc,
        ):
            self.client.evaluate(self.candidate, (b"a", b"b"), MODEL)
        self.assertFalse(seen[0].exists())
        self.assertEqual(exc.exception.reason, "quota_exhausted")
        self.assertNotIn("secret", str(exc.exception))

    def test_quota_auth_and_transient_errors_are_distinct(self) -> None:
        for reason, line in (
            ("quota_exhausted", b"ERROR: You've hit your usage limit."),
            ("quota_exhausted", b"ERROR: 429 Too Many Requests"),
            ("login_required", b"ERROR: 401 Unauthorized"),
            ("login_required", b"ERROR: refresh_token_reused"),
        ):
            with self.assertRaises(Paused) as exc:
                _failure(b"", line)
            self.assertEqual(exc.exception.reason, reason)
        with self.assertRaises(ExecutionError):
            _failure(b'{"type":"item.completed","text":"usage limit"}', b"ERROR: network timeout")

    def test_cleans_environment_before_starting_any_process(self) -> None:
        with (
            patch.dict(
                os.environ,
                {
                    "CODEX_API_KEY": "fake",
                    "OPENAI_API_KEY": "fake",
                    "OPENAI_BASE_URL": "fake",
                    "NODE_OPTIONS": "fake",
                    "REELS_HOME": "fake",
                },
            ),
            patch("sys.platform", "darwin"),
            patch.object(Path, "is_file", return_value=True),
            patch("shutil.which", return_value="/bin/echo"),
        ):
            args, env = _command(self.data, self.work, False)
        self.assertEqual(args[0], "/usr/bin/sandbox-exec")
        self.assertEqual(env["HOME"], str(self.work))
        self.assertNotIn("fake", str(env))
        self.assertEqual(set(env), {"HOME", "TMPDIR", "CODEX_HOME", "PATH", "LANG"})

    @unittest.skipUnless(sys.platform == "darwin", "Системный профиль macOS")
    def test_mac_denies_access_to_application_files_including_symlink(self) -> None:
        secret = self.data / "probe"
        secret.write_bytes(b"private")
        link = self.work / "probe"
        link.symlink_to(secret)
        (self.work / "frame").write_bytes(b"allowed")
        with patch("shutil.which", return_value="/bin/cat"):
            for name in (str(secret), "probe"):
                code, out, _ = _run(self.data, self.work, [name])
                self.assertNotEqual(code, 0)
                self.assertEqual(out, b"")
            code, out, _ = _run(self.data, self.work, ["frame"])
            self.assertEqual((code, out), (0, b"allowed"))

    def test_unsupported_sandbox_fails_closed(self) -> None:
        with (
            patch("reels.adapters.codex.cli.sys", SimpleNamespace(platform="linux")),
            self.assertRaisesRegex(ValueError, "Mac"),
        ):
            self.client.check_login()

    @unittest.skipIf(os.name == "nt", "В Windows используется Job Object")
    def test_timeout_kills_the_process_group(self) -> None:
        with (
            patch("reels.adapters.codex.cli._command", return_value=(["fake"], {})),
            patch("subprocess.Popen") as popen,
            patch("os.killpg") as kill,
            self.assertRaises(ExecutionError),
        ):
            process = popen.return_value.__enter__.return_value
            process.communicate.side_effect = subprocess.TimeoutExpired("fake", 10)
            _run(self.data, self.work, ["exec"])
        self.assertTrue(popen.call_args.kwargs["start_new_session"])
        self.assertEqual(kill.call_args.args[0], process.pid)
        process.wait.assert_called_once()
