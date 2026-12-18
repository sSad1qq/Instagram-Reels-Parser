import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.runtime.config import Config, Location, Permissions
from reels.runtime.logins import check_logins


class RuntimeConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.loc = Location(self.home, None)

    def test_private_defaults_and_initialization_keeps_edits(self) -> None:
        path = self.loc.config
        self.assertTrue(self.loc.initialize()["created"])
        self.assertEqual(path.stat().st_mode & 0o077, 0)
        cfg = Config.load(path)
        self.assertEqual(cfg, Config())
        self.assertFalse(any(cfg.enabled(Permissions(True, True, True, True)).values()))
        path.write_text('timezone="UTC"\ndigest_at="23:45"\ndigest_limit=3')
        self.assertFalse(self.loc.initialize()["created"])
        self.assertEqual(Config.load(path).digest_limit, 3)

    def test_external_actions_need_both_permissions_and_config(self) -> None:
        config = Config(
            collection_enabled=True,
            collect_at=("22:30",),
            judging_enabled=True,
            daily_calls=3,
            delivery_enabled=True,
            bot_enabled=True,
            media_enabled=True,
        )
        self.assertEqual(
            [name for name, enabled in config.enabled(Permissions()).items() if enabled],
            ["media"],
        )
        self.assertEqual(
            [name for name, enabled in config.enabled(Permissions(send=True)).items() if enabled],
            ["media", "sender"],
        )
        flags = Permissions(True, True, True, True)
        self.assertTrue(all(config.enabled(flags).values()))
        self.assertFalse(replace(config, daily_calls=0).enabled(flags)["judge"])
        self.assertFalse(replace(config, collect_at=()).enabled(flags)["collector"])

    def test_invalid_settings_cannot_enable_external_actions(self) -> None:
        path = self.loc.config
        for line in (
            'timezone="No/Such"',
            'collect_at=["09:30","09:30"]',
            'collect_at=["9:30"]',
            'collect_at=["24:00"]',
            'collect_at=["00:60"]',
            "collect_at=[true]",
            "collect_at=3",
            'digest_at="19:30:00"',
            'model="--unsafe"',
            "tick_seconds=0",
            "daily_calls=-1",
            "media_enabled=1",
            "daily_calls=true",
            "queue_limit=0",
            "media_bytes=-1",
            "clip_seconds=1",
            "session_size=51",
            "resume_percent=100",
            "digest_limit=0",
            'token="sensitive"',
            'delivery_enabled="true"',
            "invalid",
            "digest_limit=2.5",
        ):
            with self.subTest(line=line), self.assertRaises(ValueError) as error:
                path.write_text(line)
                Config.load(path)
            self.assertNotIn("sensitive", str(error.exception))
        path.chmod(0o666)
        with self.assertRaisesRegex(ValueError, "прав"):
            Config.load(path)
        link = self.home / "other"
        link.symlink_to(path)
        with self.assertRaises(ValueError):
            Config.load(link)

    def test_trial_rejects_bad_names_and_links(self) -> None:
        with patch.dict(os.environ, {"REELS_HOME": str(self.home)}):
            with self.assertRaises(ValueError):
                Location.current("../abc", create=True)
            (self.home / "trials").symlink_to(self.home, target_is_directory=True)
            with self.assertRaises(ValueError):
                Location.current("unsafe")

    def test_restart_checks_separate_login_status_without_analysing(self) -> None:
        with (
            patch("reels.runtime.logins.Codex") as client,
            patch("reels.runtime.logins._instagram", side_effect=["ok", "login_required"]) as ig,
        ):
            result = check_logins(self.home, chrome=True)
        self.assertFalse(result["ok"])
        self.assertEqual(result["restart"], {"instagram": "login_required", "codex": "ok"})
        self.assertEqual(client.return_value.check_login.call_count, 2)
        self.assertEqual(ig.call_count, 2)
        client.return_value.evaluate.assert_not_called()
