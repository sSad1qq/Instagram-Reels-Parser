"""Запуск Windows без реальных аккаунтов. Настоящие Job Objects проверяются на Windows."""

import os
import subprocess
import sys
import unittest
from contextlib import ExitStack, nullcontext
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import Mock, patch

from reels.private import make_private
from reels.runtime import logins, setup_check, setup_web, supervisor
from reels.runtime.config import Location
from reels.runtime.locks import lock_active, process_lock
from reels.runtime.scheduler import Busy, activity

_WINDOWS = SimpleNamespace(platform="win32", executable=sys.executable)


class WindowsRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        make_private(self.home, directory=True)
        self.enterContext(patch.dict(os.environ, REELS_HOME=str(self.home)))
        self.loc = Location(self.home, None)

    @unittest.skipUnless(find_spec("playwright"), "Нужны зависимости сборщика")
    def test_same_chrome_for_sign_in_and_collection(self) -> None:
        from reels.adapters.instagram import browser

        profile = self.home / "Профиль с пробелами"
        with (
            patch.object(browser, "sys", _WINDOWS),
            patch.dict(os.environ, {}, clear=True),
            patch("builtins.print") as show,
            patch("subprocess.run", return_value=Mock(returncode=0)) as run,
            patch.object(browser, "sync_playwright") as pw,
        ):
            with self.assertRaises(browser.BrowserStopped):
                browser.chrome_login(profile)
            run.assert_not_called()
            for key in ("LOCALAPPDATA", "ProgramFiles(x86)", "ProgramFiles"):
                folder = self.home / key
                os.environ[key] = str(folder)
                chrome = folder / "Google/Chrome/Application/chrome.exe"
                chrome.parent.mkdir(parents=True)
                chrome.touch()
                self.assertEqual(browser.chrome_executable(), chrome)

            browser.chrome_login(profile)
            pw.assert_not_called()
            command = run.call_args.args[0]
            self.assertEqual(command[0], str(chrome))
            self.assertIn(f"--user-data-dir={profile}", command)
            self.assertIn("--disable-background-mode", command)
            self.assertIn("--new-window", command)
            self.assertEqual(command[-1], browser.LOGIN)
            self.assertFalse(any("remote-debugging" in arg for arg in command))
            self.assertNotIn("⌘", show.call_args.args[0])

            with browser.chromium(profile, chrome=True):
                pass
            launch = pw.return_value.__enter__.return_value.chromium.launch_persistent_context
            self.assertEqual(launch.call_args.args[0], profile)
            self.assertEqual(launch.call_args.kwargs["executable_path"], chrome)
            self.assertIsNone(launch.call_args.kwargs["channel"])

    @unittest.skipUnless(find_spec("playwright"), "Нужны зависимости сборщика")
    def test_profile_release_retry_is_bounded_and_never_repeats_login(self) -> None:
        from reels.adapters.instagram import browser, feed

        def sign_in(profile: Path) -> None:
            self.assertTrue(lock_active(self.home / "collector.lock"))
            profile.mkdir()

        with (
            patch.object(logins, "sys", _WINDOWS),
            patch.object(logins, "sleep") as pause,
            patch.object(browser, "chrome_login", side_effect=sign_in) as login,
            patch.object(browser, "chromium") as launch,
            patch.object(browser, "open_page"),
            patch.object(feed, "wait_card") as wait,
        ):
            wait.return_value.data = {"ready": True}
            launch.side_effect = [browser.ProfileBusy(), nullcontext(Mock())]
            self.assertEqual(logins._instagram(self.home, chrome=True, login=True), "ok")
            login.assert_called_once()
            pause.assert_called_once()
            launch.side_effect = browser.ProfileBusy()
            self.assertEqual(logins._instagram(self.home, chrome=True), "busy")
            login.assert_called_once()
            pause.assert_called_once()
            self.assertFalse(lock_active(self.home / "collector.lock"))

    def test_windows_installation_checks_voice_and_job_dependencies(self) -> None:
        with (
            patch.object(setup_check, "sys", _WINDOWS),
            patch.object(setup_check, "import_module") as load,
            patch("subprocess.Popen", side_effect=AssertionError),
        ):
            setup_check.check_installation()
            imports = [call.args[0] for call in load.call_args_list]
            self.assertIn("win32job", imports)
            self.assertIn("win32event", imports)
            self.assertIn("reels.adapters.media.speech", imports)
        self.assertEqual(list(self.home.iterdir()), [])

    def test_default_windows_browser_and_no_unsupported_sighup(self) -> None:
        signals = Mock(spec=["signal", "SIGTERM", "SIGBREAK"])
        url = "http://127.0.0.1:8080/#private"
        with (
            patch.object(setup_web, "sys", _WINDOWS),
            patch.object(setup_web, "signal", signals),
            patch.object(os, "startfile", create=True) as start,
            patch("webbrowser.open", side_effect=AssertionError),
            patch("builtins.print"),
            patch("reels.runtime.setup_install.add_codex_to_path"),
            patch.object(setup_web, "LocalServer") as server,
        ):
            local = server.return_value.__enter__.return_value
            local.url = url
            local.handle_request.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                setup_web.serve()
            start.assert_called_once_with(url)
            self.assertEqual(signals.signal.call_count, 2)
            self.assertFalse(lock_active(self.home / "setup.lock"))

    def test_windows_job_binds_before_workers_and_stop_closes_only_its_group(self) -> None:
        job, events, api, con = Mock(), Mock(), Mock(), Mock()
        libs = {"win32job": job, "win32event": events, "win32api": api, "win32con": con}
        info = {"BasicLimitInformation": {"LimitFlags": 0}}
        job.QueryInformationJobObject.side_effect = [
            info,
            {"ActiveProcesses": 1},
            {"ActiveProcesses": 0},
        ]
        job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000
        with (
            patch.object(supervisor, "sys", _WINDOWS),
            patch.object(supervisor, "import_module", side_effect=libs.__getitem__),
            patch.object(setup_web, "sys", _WINDOWS),
            patch("subprocess.Popen") as launch,
        ):
            wizard = setup_web.Wizard(self.loc)
            wizard.job = group = supervisor.WindowsJob()
            wizard.process = setup_web._launch(self.loc, wizard.config, group)
            self.assertEqual(info["BasicLimitInformation"]["LimitFlags"], 0x2000)
            env = launch.call_args.kwargs["env"]
            self.assertEqual(env[supervisor.WINDOWS_JOB], group.name)
            with patch.dict(os.environ, env):
                stopped = supervisor._windows_stop()
                self.assertNotIn(supervisor.WINDOWS_JOB, os.environ)
                assert stopped is not None
                events.WaitForSingleObject.return_value = events.WAIT_OBJECT_0
                self.assertTrue(stopped(0))
            job.AssignProcessToJobObject.assert_called_once_with(
                job.OpenJobObject.return_value, api.GetCurrentProcess.return_value
            )
            job.OpenJobObject.return_value.Close.assert_called_once()
            child = launch.return_value
            child.poll.return_value = None
            child.wait.side_effect = [subprocess.TimeoutExpired("reels", 15), 1]
            with (
                patch.object(
                    setup_web, "activity", side_effect=[{"media": True}, {"media": False}]
                ),
                patch.object(supervisor, "sleep") as pause,
            ):
                wizard.stop()
                self.assertEqual(pause.call_count, 2)
            wizard.stop()
            events.SetEvent.assert_called_once_with(group.stop)
            child.kill.assert_called_once()
            job.TerminateJobObject.assert_called_once_with(group.handle, 1)
            group.handle.Close.assert_called_once()
            self.assertIsNone(wizard.process)
            self.assertIsNone(wizard.job)

    def test_dead_supervisor_does_not_ignore_or_steal_another_lock(self) -> None:
        api = Mock(JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE=0x2000)
        api.QueryInformationJobObject.side_effect = [
            {"BasicLimitInformation": {"LimitFlags": 0}},
            {"ActiveProcesses": 0},
        ]
        wizard = setup_web.Wizard(self.loc)
        path = self.home / "runtime-media.lock"
        with (
            process_lock(path),
            patch.object(supervisor, "import_module", return_value=api),
            patch.object(supervisor, "monotonic", side_effect=[0, 6]),
        ):
            wizard.job = group = supervisor.WindowsJob()
            wizard.process = Mock()
            wizard.process.poll.return_value = 1
            state = wizard.state()
            self.assertTrue(state["busy"])
            self.assertIn("Windows", str(state["error"]))
            self.assertTrue(lock_active(path))
            group.handle.Close.assert_called_once()

    def test_start_retries_only_lock_acquisition_and_preserves_a_real_conflict(self) -> None:
        path = self.home / "runtime-run.lock"
        with (
            patch.object(supervisor, "sys", _WINDOWS),
            ExitStack() as previous,
            patch.object(supervisor, "sleep", side_effect=lambda _: previous.close()) as pause,
        ):
            previous.enter_context(process_lock(path))
            with self.assertRaises(Busy), supervisor._runtime_lock(path):
                self.assertTrue(lock_active(path))
                raise Busy()
            pause.assert_called_once()
            self.assertFalse(lock_active(path))

        with (
            patch.object(supervisor, "sys", _WINDOWS),
            patch.object(supervisor, "monotonic", side_effect=[0, 0.6]),
            process_lock(path),
            self.assertRaises(Busy),
            supervisor._runtime_lock(path, Busy()),
        ):
            self.fail("Занятая блокировка не должна быть захвачена")

    @unittest.skipUnless(sys.platform == "win32", "Нужны настоящие Windows Job Objects")
    def test_windows_real_tree_shutdown_crash_and_immediate_restart(self) -> None:
        # Без сеансов, привязок и кандидатов процесс media ничего не отправляет в сеть.
        self.loc.initialize()
        self.loc.config.write_text("media_enabled = true\ntick_seconds = 1\n", encoding="utf-8")
        wizard = setup_web.Wizard(self.loc)
        for attempt, abrupt in enumerate((False, True, False, True, False)):
            with self.subTest(attempt=attempt, abrupt=abrupt):
                try:
                    wizard.job = supervisor.WindowsJob()
                    wizard.process = child = setup_web._launch(self.loc, wizard.config, wizard.job)
                    until = monotonic() + 20
                    while child.poll() is None and monotonic() < until:
                        active = activity(self.home)
                        if active["run"] and active["media"]:
                            break
                        sleep(0.05)
                    else:
                        self.fail("Планировщик и обработчик не запустились")
                    if abrupt:
                        child.kill()
                        child.wait(timeout=10)
                finally:
                    wizard.stop()
                self.assertFalse(any(activity(self.home).values()))
                if not abrupt:
                    self.assertEqual(child.returncode, 0)
