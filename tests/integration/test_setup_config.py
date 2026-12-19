"""Мастер меняет только расписание выбранной базы и только на остановленной установке."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.sqlite.database import open_database, read_database
from reels.private import is_private, make_private
from reels.runtime.bot import Settings
from reels.runtime.config import Config, Location
from reels.runtime.locks import process_lock
from reels.runtime.setup_config import check_database, load_config, save_config, wizard_location

MANUAL: dict[str, object] = {
    "timezone": "Europe/Berlin",
    "collect_at": ["09:15", "21:45"],
    "session_size": 5,
    "judging_enabled": False,
    "daily_calls": 0,
    "digest_at": "",
    "delivery_enabled": False,
}
AUTO = {
    **MANUAL,
    "judging_enabled": True,
    "daily_calls": 10,
    "digest_at": "22:30",
    "delivery_enabled": True,
}


class SetupConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve()
        make_private(self.home, directory=True)
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.home)}))
        self.binding = self.home / "telegram.json"
        self.loc = wizard_location()

    def bind(self, trial: str | None) -> None:
        Settings("123:" + "A" * 36, 1, trial).save(self.binding)

    def test_fresh_installation_and_repeat(self) -> None:
        self.assertEqual(self.loc, Location(self.home, None))
        check_database(self.loc)
        defaults = load_config(self.loc)
        self.assertEqual(defaults.collect_at, ("10:00", "16:30"))
        self.assertEqual(defaults.session_size, 3)
        self.assertTrue(defaults.manual_review)
        self.assertFalse(defaults.judging_enabled or defaults.delivery_enabled)
        self.assertEqual(list(self.home.iterdir()), [])
        saved = save_config(self.loc, defaults, MANUAL)
        self.assertEqual(Config.load(self.loc.config), saved)
        self.assertTrue(saved.collection_enabled and saved.bot_enabled and saved.media_enabled)
        self.assertTrue(saved.manual_review and saved.chrome)
        self.assertEqual(saved.timezone, "Europe/Berlin")
        self.assertEqual(saved.collect_at, ("09:15", "21:45"))
        self.assertEqual(saved.session_size, 5)
        self.assertTrue(is_private(self.loc.config))
        with read_database(self.loc.database) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM shows").fetchone()[0], 0)
        self.assertEqual(save_config(self.loc, saved, MANUAL), saved)
        self.assertEqual(list(self.home.glob("*.bak")), [])
        self.assertFalse(self.binding.exists())

    def test_preserves_trial_binding_other_options_and_comments(self) -> None:
        self.loc.initialize()
        primary = self.loc.config.read_bytes()
        trial = Location.current("work", create=True)
        trial.initialize()
        self.bind("work")
        original_binding = self.binding.read_bytes()
        self.assertEqual(wizard_location(), trial)
        before = (
            '# расписание\n"collect_at" = [\n  "18:00",  # вечер\n] # список\n'
            "session_size  =  2 # лимит\nqueue_limit = 250\ncleanup_enabled = true"
        ).encode()
        trial.config.write_bytes(before)
        previous = load_config(trial)
        config = save_config(trial, previous, AUTO)
        self.assertEqual(config, Config.load(trial.config))
        self.assertTrue(config.judging_enabled and config.delivery_enabled)
        self.assertFalse(config.manual_review)
        self.assertTrue(config.cleanup_enabled)
        self.assertEqual(config.queue_limit, 250)
        text = trial.config.read_text()
        for item in ("# расписание", "# вечер", "# список", "  =  5 # лимит", "manual_review"):
            self.assertIn(item, text)
        (backup,) = trial.data.glob("runtime.toml.*.bak")
        self.assertEqual(backup.read_bytes(), before)
        self.assertTrue(is_private(backup))
        self.assertEqual(self.loc.config.read_bytes(), primary)
        self.assertEqual(self.binding.read_bytes(), original_binding)
        self.assertNotIn(Settings.load(self.binding).token, text)

    def test_invalid_fields_do_not_write(self) -> None:
        defaults = load_config(self.loc)
        changes: list[dict[str, object]] = [
            {"token": "не сохранять"},
            {"cleanup_enabled": True},
            {"timezone": "Invalid/Zone"},
            {"collect_at": "03:00"},
            {"collect_at": []},
            {"collect_at": [f"{i:02d}:00" for i in range(13)]},
            {"collect_at": ["12:00", "12:00"]},
            {"collect_at": ["24:00"]},
            {"collect_at": [False]},
            {"session_size": True},
            {"session_size": 51},
            {"judging_enabled": 0},
            {"judging_enabled": True},
            {"daily_calls": 1},
            {"delivery_enabled": True},
            {"digest_at": "22:00"},
            {**AUTO, "digest_at": ""},
            {**AUTO, "daily_calls": False},
            {**AUTO, "daily_calls": -1},
        ]
        for change in changes:
            with self.subTest(change=change), self.assertRaises(ValueError):
                save_config(self.loc, defaults, {**MANUAL, **change})
        with self.assertRaises(ValueError):
            save_config(self.loc, defaults, {})
        self.assertEqual(list(self.home.iterdir()), [])

    def test_rejects_stale_schedule_or_binding(self) -> None:
        previous = save_config(self.loc, load_config(self.loc), MANUAL)
        current = save_config(self.loc, previous, AUTO)
        with self.assertRaisesRegex(ValueError, "изменились"):
            save_config(self.loc, previous, MANUAL)
        self.bind("other")
        with self.assertRaisesRegex(ValueError, "Привязка"):
            save_config(self.loc, current, MANUAL)
        self.assertEqual(load_config(self.loc), current)
        self.assertFalse((self.home / "trials").exists())

    def test_external_edit_while_saving_wins(self) -> None:
        self.loc.initialize()
        previous = load_config(self.loc)
        original_load = Config.load

        def edit(path: Path) -> Config:
            config = original_load(path)
            if path == self.loc.config:
                path.write_text("session_size = 12\n", encoding="utf-8")
            return config

        with patch.object(Config, "load", side_effect=edit):
            with self.assertRaisesRegex(ValueError, "изменились"):
                save_config(self.loc, previous, MANUAL)
        self.assertEqual(load_config(self.loc).session_size, 12)
        self.assertEqual(list(self.home.glob("*.bak")), [])
        self.assertEqual(list(self.home.glob(".setup-*")), [])

    def test_no_following_symlinks_or_creating_an_invalid_trial(self) -> None:
        self.bind("../another")
        with self.assertRaises(ValueError):
            wizard_location()
        self.bind("work")
        (self.home / "trials").symlink_to(self.home)
        with self.assertRaises(ValueError):
            wizard_location()
        self.binding.unlink()
        self.binding.symlink_to(self.home / "missing")
        with self.assertRaises(ValueError):
            wizard_location()
        self.binding.unlink()
        self.loc.config.symlink_to(self.home / "missing")
        with self.assertRaises(ValueError):
            load_config(self.loc)
        (self.home / "reels.sqlite3").symlink_to(self.home / "missing")
        with self.assertRaises(ValueError):
            check_database(self.loc)
        self.assertFalse((self.home / "missing").exists())

    def test_missing_database_with_binding_is_not_recreated(self) -> None:
        self.bind(None)
        with self.assertRaisesRegex(ValueError, "база привязанного бота"):
            save_config(self.loc, load_config(self.loc), MANUAL)
        self.assertFalse((self.home / "reels.sqlite3").exists())

    def test_no_migration_or_writing_during_recovery(self) -> None:
        self.loc.initialize()
        original = self.loc.config.read_bytes()
        with open_database(self.loc.database) as db:
            db.execute("INSERT INTO recovery_hold VALUES(1, '2026', 12, NULL, NULL)")
        with self.assertRaisesRegex(ValueError, "сверки"):
            save_config(self.loc, load_config(self.loc), MANUAL)
        with open_database(self.loc.database, recovery=True) as db:
            db.execute("PRAGMA user_version=1")
        before = self.loc.database.read_bytes()
        with self.assertRaisesRegex(ValueError, "текущая версия"):
            save_config(self.loc, load_config(self.loc), AUTO)
        self.assertEqual(self.loc.database.read_bytes(), before)
        self.assertEqual(self.loc.config.read_bytes(), original)

    def test_running_process_prevents_save(self) -> None:
        self.loc.initialize()
        before = self.loc.config.read_bytes()
        for name in ("runtime-run", "runtime-media", "bot", "collector", "sender", "judge"):
            with self.subTest(name=name), process_lock(self.home / f"{name}.lock"):
                with self.assertRaises(ValueError):
                    save_config(self.loc, load_config(self.loc), MANUAL)
        self.assertEqual(self.loc.config.read_bytes(), before)
        self.assertEqual(list(self.home.glob("*.bak")), [])
