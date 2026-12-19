"""Приватный профиль, блокировки между процессами и ACL NTFS на временных файлах."""

import os
import subprocess
import sys
import unittest
from importlib import import_module
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

from reels.adapters.artifacts import media_directory, publish, verify_file
from reels.application.collector import MediaFile
from reels.private import is_link, is_private, make_private, private_mkdir
from reels.runtime.bot import Settings
from reels.runtime.config import Config, Location
from reels.runtime.locks import lock_active, process_lock
from reels.runtime.paths import data_root, trial_directory
from reels.runtime.recovery import backup, verify

_CHILD = """
import os, sys
from pathlib import Path
from reels.runtime.locks import lock_active, process_lock

path = Path(sys.argv[1])
active = lock_active(path)
try:
    with process_lock(path):
        if active:
            sys.exit(9)
        os._exit(19)
except ValueError:
    sys.exit(17 if active else 11)
"""


class PrivateFilesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.root = self.base / "Профиль Reels"
        self.enterContext(patch.dict(os.environ, {"REELS_HOME": str(self.root)}))
        self.assertEqual(data_root(create=False), self.root)
        self.assertFalse(self.root.exists())
        self.assertEqual(data_root(), self.root)
        self.assertTrue(is_private(self.root, directory=True))
        self.binding = self.root / "telegram.json"

    def test_existing_paths_and_windows_default(self) -> None:
        del os.environ["REELS_HOME"]
        local = self.base / "Local AppData"
        os.environ["LOCALAPPDATA"] = str(local)
        with patch.object(Path, "home", return_value=self.base):
            if sys.platform == "win32":
                expected = local / "Instagram-Reels-Parser"
            elif sys.platform == "darwin":
                expected = self.base / "Library/Application Support/instagram-reels-parser"
            else:
                expected = self.base / ".local/share/instagram-reels-parser"
            self.assertEqual(data_root(create=False), expected)
            self.assertFalse(expected.exists())
            self.assertEqual(data_root(), expected)
            self.assertTrue(is_private(expected, directory=True))

    def test_private_secret_updates_and_failed_publication_leave_no_temporary_files(self) -> None:
        first, second = Settings("first", 1, None), Settings("second", 2, None)
        first.save(self.binding, exclusive=True)
        with self.assertRaises(FileExistsError):
            second.save(self.binding, exclusive=True)
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(OSError):
            second.save(self.binding)
        self.assertEqual(Settings.load(self.binding), first)
        second.save(self.binding)
        self.assertEqual(Settings.load(self.binding), second)
        self.assertTrue(is_private(self.binding))
        self.assertEqual(list(self.root.iterdir()), [self.binding])

    def test_private_config_database_media_and_recovery(self) -> None:
        loc = Location.current("example", create=True)
        loc.initialize()
        self.assertTrue(is_private(loc.data, directory=True))
        self.assertTrue(is_private(loc.database))
        self.assertTrue(is_private(loc.config))
        self.assertEqual(Config.load(loc.config), Config())
        folder = media_directory(loc.data)
        key = "a" * 32
        (frame,) = publish(folder, key, (MediaFile(1, 0, b"example"),))
        self.assertTrue(is_private(verify_file(folder, key, frame)))
        target = self.base / "Резервная копия"
        backup(loc, target)
        self.assertTrue(is_private(target, directory=True))
        self.assertTrue(is_private(target / "manifest.json"))
        self.assertTrue(is_private(target / "snapshot.sqlite3"))
        self.assertEqual(verify(target)["trial"], loc.trial)

    def test_lock_excludes_other_handles_and_processes_and_survives_abrupt_exit(self) -> None:
        path = self.root / "run.lock"
        self.assertFalse(lock_active(path))
        self.assertFalse(path.exists())

        def child() -> int:
            return subprocess.run(
                [sys.executable, "-I", "-c", _CHILD, str(path)], cwd=self.base, timeout=20
            ).returncode

        with process_lock(path):
            self.assertTrue(lock_active(path))
            with (
                self.assertRaisesRegex(RuntimeError, "занят"),
                process_lock(path, RuntimeError("занят")),
            ):
                self.fail("Получена повторная блокировка")
            self.assertEqual(child(), 17)
        self.assertEqual(child(), 19)
        deadline = monotonic() + 5
        while lock_active(path) and monotonic() < deadline:
            sleep(0.05)
        with process_lock(path):
            self.assertTrue(lock_active(path))
        self.assertFalse(lock_active(path))

    @unittest.skipUnless(sys.platform == "win32", "Нужны ACL NTFS")
    def test_windows_explicit_user_acl_rejects_an_extra_reader(self) -> None:
        sec = import_module("win32security")
        nt = import_module("ntsecuritycon")
        api = import_module("win32api")
        token = sec.OpenProcessToken(api.GetCurrentProcess(), nt.TOKEN_QUERY)
        try:
            user = sec.GetTokenInformation(token, sec.TokenUser)[0]
        finally:
            token.Close()
        expected = sec.ConvertSidToStringSid(user)
        Settings("private", 1, None).save(self.binding)
        info = sec.DACL_SECURITY_INFORMATION | sec.OWNER_SECURITY_INFORMATION
        descriptor = sec.GetNamedSecurityInfo(str(self.binding), sec.SE_FILE_OBJECT, info)
        self.assertEqual(
            sec.ConvertSidToStringSid(descriptor.GetSecurityDescriptorOwner()), expected
        )
        acl = descriptor.GetSecurityDescriptorDacl()
        self.assertEqual(acl.GetAceCount(), 1)
        self.assertEqual(sec.ConvertSidToStringSid(acl.GetAce(0)[2]), expected)
        everyone = sec.ConvertStringSidToSid("S-1-1-0")
        acl = sec.ACL()
        acl.AddAccessAllowedAceEx(sec.ACL_REVISION_DS, 0, nt.FILE_ALL_ACCESS, user)
        acl.AddAccessAllowedAceEx(sec.ACL_REVISION_DS, 0, nt.FILE_GENERIC_READ, everyone)
        sec.SetNamedSecurityInfo(
            str(self.binding),
            sec.SE_FILE_OBJECT,
            sec.DACL_SECURITY_INFORMATION,
            None,
            None,
            acl,
            None,
        )
        self.assertFalse(is_private(self.binding))
        with self.assertRaises(ValueError):
            Settings.load(self.binding)
        make_private(self.binding)
        self.assertTrue(is_private(self.binding))

    @unittest.skipUnless(sys.platform == "win32", "Нужны точки подключения NTFS")
    def test_junction_cannot_redirect_trials_artifacts_or_data_root(self) -> None:
        other = self.base / "Другой каталог"
        private_mkdir(other)
        for name in ("trials", "artifacts"):
            link = self.root / name
            subprocess.run(
                ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(other)],
                check=True,
                capture_output=True,
                timeout=10,
            )
            self.assertTrue(is_link(link))
            self.assertFalse(is_private(link, directory=True))
            with self.assertRaises(ValueError):
                make_private(link, directory=True)
            with (
                patch.dict(os.environ, {"REELS_HOME": str(link / "new")}),
                self.assertRaises(ValueError),
            ):
                data_root()
        with self.assertRaises(ValueError):
            trial_directory(self.root, "example")
        with self.assertRaises(ValueError):
            media_directory(self.root)
        self.assertEqual(list(other.iterdir()), [])
