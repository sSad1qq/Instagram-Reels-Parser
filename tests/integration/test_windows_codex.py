"""Codex для Windows. Тестовые привязки и архивы исключают реальные запросы к аккаунтам."""

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from reels.adapters.codex import cli, windows
from reels.application.collector import Artifact
from reels.application.judge import MODEL, Candidate, ExecutionError
from reels.application.media import Transcript
from reels.private import is_private, make_private, private_mkdir
from reels.runtime import setup_accounts as accounts
from reels.runtime import setup_install as install
from reels.runtime.config import Location


class WindowsCodexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.folder / "Профиль Reels"
        private_mkdir(self.root)
        self.loc = Location(self.root, None)
        self.enterContext(
            patch.dict(
                os.environ,
                LOCALAPPDATA=str(self.folder / "Local"),
                SystemRoot=os.environ.get("SystemRoot", str(self.folder / "Windows")),
                CODEX_HOME=str(self.folder / "desktop"),
                OPENAI_API_KEY="test_secret",
                OPENAI_BASE_URL="test_secret",
                REELS_HOME=str(self.root),
                NODE_OPTIONS="test_secret",
            )
        )
        self.enterContext(patch("platform.machine", return_value="AMD64"))
        for module in (cli, accounts, install):
            self.enterContext(patch.object(module, "sys", SimpleNamespace(platform="win32")))
        self.binary = cli.windows_binary()
        self.profile = accounts.codex_home(self.loc)

    def test_installs_exact_official_member_and_checks_file_again_before_launch(self) -> None:
        content = b"fixture not an executable"
        source = self.folder / "archive.tar.gz"
        with tarfile.open(source, "w:gz") as archive:
            entry = tarfile.TarInfo("codex-x86_64-pc-windows-msvc.exe")
            entry.size = len(content)
            archive.addfile(entry, io.BytesIO(content))

        def fetch(args: list[str], check: bool, timeout: int) -> None:
            self.assertTrue(check and timeout > 0)
            self.assertEqual(Path(args[0]), Path(os.environ["SystemRoot"]) / "System32/curl.exe")
            self.assertIn("=https", args)
            self.assertEqual(
                args[-1],
                "https://github.com/openai/codex/releases/download/rust-v0.177.4/"
                "codex-x86_64-pc-windows-msvc.exe.tar.gz",
            )
            shutil.copyfile(source, args[args.index("--output") + 1])

        original_path = os.environ.get("PATH")
        with (
            patch("subprocess.run", side_effect=fetch),
            patch("shutil.which", return_value="unsafe.cmd"),
        ):
            self.assertFalse(install.codex_available())
            with self.assertRaisesRegex(ValueError, "сумма"):
                install.install_codex()
            self.assertFalse(self.binary.exists())
            with patch.object(install, "_WIN_SHA256", install._digest(source)):
                with self.assertRaisesRegex(ValueError, "файл"):
                    install.install_codex()
                self.assertFalse(self.binary.exists())
                with patch.object(
                    cli, "WINDOWS_BINARY_SHA256", hashlib.sha256(content).hexdigest()
                ):
                    install.install_codex()
                    self.assertTrue(install.codex_available())
                    self.assertEqual(cli.executable(), str(self.binary))
                    install.add_codex_to_path()
                    self.assertEqual(os.environ.get("PATH"), original_path)
                    self.binary.write_bytes(b"modified")
                    self.assertIsNone(cli.executable())

    def test_browser_login_and_exec_never_use_the_desktop_account(self) -> None:
        calls: list[list[str]] = []

        def run(
            root: Path,
            work: Path,
            args: list[str],
            env: dict[str, str],
            prompt: bytes,
            *,
            login: bool,
        ) -> tuple[int, bytes, bytes]:
            self.assertEqual(root, self.root)
            self.assertTrue(is_private(work, directory=True))
            self.assertFalse(work.is_relative_to(self.root))
            self.assertEqual(args[0], str(self.binary))
            self.assertNotIn(str(self.root), str(args))
            self.assertEqual(env["USERPROFILE"], str(work))
            self.assertNotIn("test_secret", str(env))
            self.assertNotIn("REELS_HOME", env)
            self.assertNotEqual(env["CODEX_HOME"], os.environ["CODEX_HOME"])
            self.assertIn('cli_auth_credentials_store="file"', args)
            calls.append(args)
            if login:
                self.assertEqual(args[-2:], ["login", "status"])
                return 0, b"Logged in using ChatGPT\r\n", b""
            self.assertEqual(Path(env["CODEX_HOME"]), self.profile)
            self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
            self.assertIn("--ignore-user-config", args)
            self.assertIn("--ignore-rules", args)
            for feature in ("hooks", "apps", "plugins", "shell_tool", "code_mode", "browser_use"):
                self.assertEqual(args[args.index(feature) - 1], "--disable")
            self.assertNotIn("private-caption", str(args))
            self.assertIn(b"private-caption", prompt)
            (work / "result.json").write_bytes(b"sample")
            return 0, b"", b""

        with (
            patch.object(accounts, "executable", return_value=str(self.binary)),
            patch.object(cli, "executable", return_value=str(self.binary)),
            patch("subprocess.Popen") as popen,
            patch.object(windows, "run", side_effect=run),
            patch.object(accounts, "_speech") as speech,
        ):
            child = popen.return_value.__enter__.return_value
            child.poll.return_value = 0

            def login(timeout: int) -> int:
                self.assertGreater(timeout, 0)
                self.assertEqual(popen.call_args.args[0], [str(self.binary), "login"])
                opts = popen.call_args.kwargs
                self.assertEqual(opts["stdout"], subprocess.DEVNULL)
                self.assertEqual(opts["stderr"], subprocess.DEVNULL)
                self.assertNotIn("test_secret", str(opts["env"]))
                stage = opts["cwd"]
                self.assertEqual(opts["env"]["CODEX_HOME"], str(stage))
                self.assertNotEqual(stage, self.profile)
                auth = stage / "auth.json"
                auth.write_bytes(b"local")
                make_private(auth)
                return 0

            child.wait.side_effect = login
            accounts.codex(self.loc, login=True, progress=lambda _: None)
            speech.assert_called_once()
            candidate = Candidate(
                "abc",
                (Artifact(1, 0, 1, "b" * 64),),
                Transcript("unavailable"),
                "private-caption",
                [],
                [],
            )
            result = cli.Codex(self.root).evaluate(candidate, (b"frame",), MODEL)
        self.assertEqual(result, b"sample")
        self.assertEqual(len(calls), 3)
        self.assertEqual((self.profile / "auth.json").read_bytes(), b"local")
        self.assertTrue(is_private(self.profile / "auth.json"))
        self.assertFalse(Path(os.environ["CODEX_HOME"]).exists())

    def test_no_fallback_to_personal_profile_or_unrestricted_process(self) -> None:
        work = self.folder / "temp"
        private_mkdir(work)
        with self.assertRaisesRegex(ValueError, "профиль"):
            cli._command(self.root, work, False)
        with (
            patch.object(cli, "executable", return_value=str(self.binary)),
            patch.object(windows, "run", side_effect=ExecutionError),
            patch("subprocess.Popen") as popen,
            self.assertRaises(ExecutionError),
        ):
            cli.Codex(self.root, home=self.profile).check_login()
        popen.assert_not_called()

    def test_timeout_terminates_only_the_job_before_closing_handles(self) -> None:
        proc, job, api, event = [MagicMock() for _ in range(4)]
        child, thread = MagicMock(), MagicMock()
        proc.CreateProcessAsUser.return_value = child, thread, 1, 2
        event.WaitForSingleObject.return_value = 258
        event.WAIT_OBJECT_0 = 0
        with (
            patch.multiple(windows, create=True, process=proc, job=job, api=api, event=event),
            self.assertRaises(ExecutionError),
        ):
            windows._start(object(), [str(self.binary)], {}, self.folder, object(), 1)
        job.AssignProcessToJobObject.assert_called_once_with(
            job.CreateJobObject.return_value, child
        )
        flags = proc.CreateProcessAsUser.call_args.args[6]
        self.assertTrue(flags & 0x8)
        self.assertFalse(flags & 0x08000000)
        proc.ResumeThread.assert_called_once_with(thread)
        api.TerminateProcess.assert_called_once_with(child, 1)
        job.CreateJobObject.return_value.Close.assert_called_once()
        thread.Close.assert_called_once()
        child.Close.assert_called_once()

    @unittest.skipUnless(os.name == "nt", "Проверка токена и ACL на реальной Windows")
    def test_restricted_process_reads_frames_but_cannot_read_the_database(self) -> None:
        private_mkdir(self.profile)
        auth = self.profile / "auth.json"
        auth.write_bytes(b"fixture")
        make_private(auth)
        secret = self.root / "private.txt"
        secret.write_bytes(b"private")
        make_private(secret)
        command = str(Path(os.environ["SystemRoot"]) / "System32/cmd.exe")
        for allowed in (True, False):
            with TemporaryDirectory(dir=self.folder) as temp:
                work = Path(temp)
                make_private(work, directory=True)
                frame = work / "frame.txt"
                frame.write_bytes(b"visible")
                result = windows.run(
                    self.root,
                    work,
                    [command, "/d", "/q", "/c", "type", str(frame if allowed else secret)],
                    cli.windows_env(work, self.profile),
                    b"",
                    login=True,
                )
                if allowed:
                    self.assertEqual(result[:2], (0, b"visible"), result[2])
                else:
                    self.assertNotEqual(result[0], 0)
                    self.assertNotIn(b"private", result[1])
        self.assertEqual(secret.read_bytes(), b"private")
        self.assertTrue(is_private(secret))

    @unittest.skipUnless(
        os.name == "nt" and os.getenv("REELS_CODEX_TESTS") == "1",
        "По запросу скачиваем версию Windows с проверкой SHA256 без реального входа",
    )
    def test_official_windows_cli_starts_under_restricted_token(self) -> None:
        install.install_codex()
        private_mkdir(self.profile)
        auth = self.profile / "auth.json"
        auth.write_bytes(b'{"OPENAI_API_KEY":"fixture-key-never-used"}')
        make_private(auth)
        with TemporaryDirectory(dir=self.folder) as temp:
            work = Path(temp)
            make_private(work, directory=True)
            code, out, err = cli._run(self.root, work, ["--version"], home=self.profile)
        self.assertEqual(code, 0, err)
        self.assertIn(cli.WINDOWS_VERSION.encode(), out)
        with TemporaryDirectory(dir=self.folder) as temp:
            work = Path(temp)
            make_private(work, directory=True)
            code, out, err = cli._run(
                self.root, work, ["login", "status"], login=True, home=self.profile
            )
        self.assertEqual(code, 0)
        self.assertIn(b"API key", out + err)
        self.assertNotIn(b"Logged in using ChatGPT", out + err)
