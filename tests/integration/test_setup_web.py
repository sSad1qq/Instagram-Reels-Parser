"""HTTP-мастер на loopback. Вместо входов, скачивания и дочерних процессов — заглушки."""

import json
import sys
import unittest
from collections.abc import Callable
from contextlib import closing
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from time import monotonic, sleep
from unittest.mock import patch

from reels.adapters.sqlite.database import open_database
from reels.private import make_private
from reels.runtime import setup_web as web
from reels.runtime.bot import Settings
from reels.runtime.config import WORKERS, Config, Location
from reels.runtime.locks import process_lock

from .test_setup_config import AUTO, MANUAL

TOKEN = "123:" + "B" * 36
OWNER = 8877665544
BASIC = {"poll": True, "collect": True}
ALL = {**BASIC, "send": True, "use_codex": True}


class SetupWebTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        make_private(self.home, directory=True)
        self.loc = Location(self.home, None)
        self.binding = self.home / "telegram.json"
        self.enterContext(patch("socket.getfqdn", side_effect=AssertionError("Обратный DNS")))
        self.enterContext(patch("reels.runtime.setup_web.print", create=True))
        self.enterContext(patch("reels.runtime.setup_install.codex_available", return_value=True))
        self.enterContext(patch.object(web, "find_spec", return_value=True))
        self.enterContext(patch("reels.runtime.setup_accounts.instagram"))
        self.codex = self.enterContext(patch("reels.runtime.setup_accounts.codex"))
        self.telegram = self.enterContext(patch("reels.runtime.setup_accounts.telegram"))
        self.telegram.side_effect = self.pair
        self.spawn = self.enterContext(patch("reels.runtime.setup_web.subprocess.Popen"))
        self.child = self.spawn.return_value
        self.child.poll.return_value = None
        self.server = self.enterContext(web.LocalServer(web.Wizard(self.loc)))
        thread = Thread(target=self.server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(self.server.shutdown)

    def pair(self, loc: Location, token: str, link: Callable[[str], None]) -> None:
        with open_database(loc.data / "reels.sqlite3"):
            pass
        Settings(token, OWNER, loc.trial).save(self.binding)

    def request(
        self,
        action: str,
        data: object = None,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        method: str = "POST",
    ) -> dict[str, object]:
        server = self.server
        fields = {
            "Origin": server.origin,
            "Content-Type": "application/json",
            "X-Reels-Setup": server.key,
            **(headers or {}),
        }
        body = json.dumps({} if data is None else data)
        with closing(HTTPConnection("127.0.0.1", server.server_port, timeout=3)) as client:
            client.request(method, "/api/" + action, body, fields)
            response = client.getresponse()
            self.assertEqual(response.status, status)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
            raw = response.read().decode()
        for private in (TOKEN, str(OWNER), server.key, str(self.home)):
            self.assertNotIn(private, raw)
        return dict(json.loads(raw)) if raw else {}

    def action(self, name: str, data: object = None, *, fail: bool = False) -> dict[str, object]:
        state = self.request(name, data)
        deadline = monotonic() + 5
        while state["task"] and monotonic() < deadline:
            sleep(0.005)
            state = self.request("state")
        self.assertFalse(state["task"])
        self.assertEqual(bool(state["error"]), fail, state["error"])
        return state

    def configure(self, *, automatic: bool = False) -> None:
        self.action("instagram")
        self.assertTrue(self.action("telegram", {"token": TOKEN})["bound"])
        if automatic:
            (self.home / "codex.linked").touch(mode=0o600)
            self.action("codex")
        self.assertTrue(self.action("save", AUTO if automatic else MANUAL)["saved"])

    def fake_workers(self) -> None:
        def active(data: Path) -> dict[str, bool]:
            return dict.fromkeys(("run", *WORKERS), self.server.wizard.process is not None)

        self.enterContext(patch.object(web, "activity", side_effect=active))

    def test_only_local_session_can_read_or_change_state(self) -> None:
        server = self.server
        self.assertEqual(server.server_address[0], "127.0.0.1")
        self.assertEqual(server.url, server.origin + "/#" + server.key)
        with web.LocalServer(server.wizard) as second:
            self.assertNotEqual(second.key, server.key)
            for headers in (
                {"Host": "example.invalid"},
                {"Origin": second.origin},
                {"Origin": "null"},
                {"X-Reels-Setup": ""},
                {"X-Reels-Setup": second.key},
                {"Content-Type": "text/plain"},
            ):
                self.request("telegram", {"token": TOKEN}, headers=headers, status=403)
        self.telegram.assert_not_called()
        self.request("state", method="GET", status=404)
        self.request("unknown", status=404)
        self.request("telegram", ["not a dict"], status=400)
        self.request("telegram", {"token": "a" * 4097}, status=400)
        initial = self.request("init")
        self.assertIn("zones", initial)
        self.assertEqual(initial["platform"], "windows" if sys.platform == "win32" else "mac")

    def test_pairing_link_is_temporary_and_another_action_cannot_interrupt(self) -> None:
        waiting, release = Event(), Event()
        url = "https://t.me/example_bot?start=test"

        def pair(loc: Location, token: str, link: Callable[[str], None]) -> None:
            link(url)
            waiting.set()
            release.wait(5)
            self.pair(loc, token, link)

        self.telegram.side_effect = pair
        try:
            self.request("telegram", {"token": TOKEN})
            self.assertTrue(waiting.wait(3))
            self.assertEqual(self.request("state")["link"], url)
            self.request("save", MANUAL, status=409)
        finally:
            release.set()
        state = self.action("state")
        self.assertTrue(state["bound"])
        self.assertEqual(state["link"], "")
        self.telegram.side_effect = RuntimeError(TOKEN)
        self.action("telegram", fail=True)

    def test_another_instance_cannot_be_started_or_stopped(self) -> None:
        with process_lock(self.home / "bot.lock"):
            self.assertTrue(self.request("state")["busy"])
            self.request("start", BASIC, status=409)
            self.action("stop")
            self.assertTrue(self.request("state")["busy"])
        self.child.terminate.assert_not_called()
        self.spawn.assert_not_called()

    def test_manual_schedule_and_stop_only_our_child(self) -> None:
        self.action("save", MANUAL, fail=True)
        self.configure()
        self.assertTrue(Config.load(self.loc.config).manual_review)
        self.action("start", {"collect": True}, fail=True)
        self.spawn.assert_not_called()
        self.fake_workers()
        state = self.action("start", ALL)
        self.assertTrue(state["running"])
        self.assertIsNotNone(state["report"])
        args = self.spawn.call_args.args[0]
        self.assertNotIn("--send", args)
        self.assertNotIn("--use-codex", args)
        self.assertNotIn("--apply-cleanup", args)
        self.codex.assert_not_called()
        self.request("start", ALL, status=409)
        self.assertFalse(self.action("stop")["running"])
        self.action("stop")
        if sys.platform == "win32":
            self.child.terminate.assert_not_called()
        else:
            self.child.terminate.assert_called_once()
        self.child.wait.assert_called_once()

    def test_automatic_schedule_requires_independent_permissions(self) -> None:
        self.configure()
        self.action("save", AUTO, fail=True)
        (self.home / "codex.linked").touch(mode=0o600)
        self.action("codex")
        self.action("save", AUTO)
        self.server.wizard = web.Wizard(self.loc)
        for option in ("collect", "poll", "send", "use_codex"):
            self.action("start", {**ALL, option: 1}, fail=True)
        self.spawn.assert_not_called()
        self.fake_workers()
        self.action("start", ALL)
        args = self.spawn.call_args.args[0]
        self.assertTrue({"--collect", "--poll", "--use-codex", "--send"}.issubset(args))
        self.action("stop")

    def test_changed_binding_on_restart_must_be_reviewed(self) -> None:
        self.configure()
        self.server.wizard = web.Wizard(self.loc)
        self.assertTrue(self.request("state")["saved"])
        Settings(TOKEN, OWNER + 1, None).save(self.binding)
        self.action("start", BASIC, fail=True)
        self.spawn.assert_not_called()

    def test_dead_supervisor_does_not_appear_running(self) -> None:
        self.configure()
        self.fake_workers()
        self.assertTrue(self.action("start", BASIC)["running"])
        self.child.poll.return_value = 1
        state = self.request("state")
        self.assertFalse(state["running"])
        self.assertTrue(state["error"])
        self.assertIsNone(state["report"])
        self.action("stop")
        self.child.terminate.assert_not_called()

    def test_binding_changed_while_checking_codex_must_be_reviewed(self) -> None:
        self.configure(automatic=True)
        self.fake_workers()
        self.codex.side_effect = lambda *a, **kw: Settings(TOKEN, OWNER + 1, None).save(
            self.binding
        )
        self.action("start", ALL, fail=True)
        self.spawn.assert_not_called()
