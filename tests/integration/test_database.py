import sqlite3
import unittest
from contextlib import closing
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.adapters.sqlite import database
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.storage import load_sample, save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.application.probe import Sample
from reels.private import is_private


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.path = Path(self.enterContext(TemporaryDirectory())) / "reels.sqlite3"

    def test_setup_on_empty_file_and_reopen(self) -> None:
        self.path.touch()
        for _ in range(2):
            with open_database(self.path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO show_authors VALUES (1, 0, 'test')")
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")

    def test_upgrade_v1_preserves_show_even_after_failed_migration(self) -> None:
        feed = synthetic_observation()
        sample = Sample(1, feed, None)
        first = files("reels.adapters.sqlite").joinpath("001_storage.sql")
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            db.executescript(first.read_text(encoding="utf-8"))
            db.execute("PRAGMA application_id = 0x5245454C")
            db.execute("PRAGMA user_version = 1")
            save_sample(db, feed.session_id, sample)

        before = self.path.read_bytes()
        broken = self.path.parent / "broken.sql"
        broken.write_text("CREATE TABLE jobs (id INTEGER); INVALID SQL;", encoding="utf-8")
        with (
            patch.object(database, "_MIGRATIONS", (first.name, broken.name)),
            patch.object(database, "files", return_value=self.path.parent),
            self.assertRaises(sqlite3.OperationalError),
            open_database(self.path),
        ):
            self.fail("Открыта частично обновлённая база")
        self.assertEqual(self.path.read_bytes(), before)

        for _ in range(2):
            with open_database(self.path) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 15)
                self.assertEqual(load_sample(db, feed.session_id, 1), sample)
                self.assertEqual(db.execute("SELECT count(*) FROM jobs").fetchone()[0], 0)
                self.assertEqual(db.execute("SELECT count(*) FROM job_pauses").fetchone()[0], 0)
                self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_new_file_is_private_and_symlinks_are_rejected(self) -> None:
        with open_database(self.path):
            self.assertTrue(is_private(self.path))
        link = self.path.with_name("link.sqlite3")
        link.symlink_to(self.path)
        with self.assertRaises(ValueError), open_database(link):
            self.fail("Открыта база по символической ссылке")

    def test_incomplete_schema_is_not_silently_recreated(self) -> None:
        with open_database(self.path) as db:
            db.execute("DROP TABLE measurements")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "таблицы"), open_database(self.path):
            self.fail("Продолжена работа с неполной схемой")
        self.assertEqual(self.path.read_bytes(), before)

    def test_unknown_database_and_future_version_are_untouched(self) -> None:
        for version in (0, 1):
            other = self.path.with_name(f"other-{version}.db")
            with closing(sqlite3.connect(other, autocommit=True)) as db:
                db.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
                db.execute(f"PRAGMA user_version = {version}")
            before = other.read_bytes()
            with self.assertRaises(ValueError), open_database(other):
                self.fail("Открыта чужая база")
            self.assertEqual(other.read_bytes(), before)
        with open_database(self.path) as db:
            db.execute("PRAGMA user_version = 999")
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "999"), open_database(self.path):
            self.fail("Открыта более новая схема")
        self.assertEqual(self.path.read_bytes(), before)

    def test_failed_migration_rolls_back_schema_and_version_together(self) -> None:
        broken = self.path.parent / "broken.sql"
        broken.write_text("CREATE TABLE unfinished (id INTEGER); INVALID SQL;", encoding="utf-8")
        with (
            patch.object(database, "_MIGRATIONS", (broken.name,)),
            patch.object(database, "files", return_value=self.path.parent),
            self.assertRaises(sqlite3.OperationalError),
            open_database(self.path),
        ):
            self.fail("Открыта частично обновлённая база")
        with closing(sqlite3.connect(self.path, autocommit=True)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 0)
            self.assertEqual(db.execute("PRAGMA application_id").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT name FROM sqlite_master").fetchall(), [])
        with open_database(self.path) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM shows").fetchone()[0], 0)
