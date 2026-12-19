"""Установка CLI в изолированной папке. Тесты не запускают бинарник и не используют сеть."""

import hashlib
import io
import os
import shutil
import subprocess
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from reels.runtime import setup_install as cli


@unittest.skipIf(os.name == "nt", "Проверка кэша macOS. Windows проверяется отдельно.")
class SetupInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, HOME=str(self.home), PATH=str(self.home)))
        self.enterContext(patch("platform.machine", return_value="arm64"))
        self.enterContext(patch("sys.platform", "darwin"))
        self.download = self.enterContext(patch("subprocess.run"))
        self.target = cli._directory() / "codex"

    def test_existing_executable_has_priority_without_changes(self) -> None:
        original = self.home / "codex"
        original.write_bytes(b"existing")
        original.chmod(0o700)
        cli.install_codex()
        cli.add_codex_to_path()
        self.download.assert_not_called()
        self.assertEqual(os.environ["PATH"], str(self.home))
        self.assertEqual(original.read_bytes(), b"existing")
        self.assertFalse(self.target.parent.exists())

    def test_cache_requires_verified_bytes_and_preserves_session(self) -> None:
        source = self.home / "fixture.tar.gz"
        content = b"fixture"
        with tarfile.open(source, "w:gz") as archive:
            member = tarfile.TarInfo(cli._MEMBER)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))
        before = os.environ.get("CODEX_HOME")

        def fetch(args: list[str], check: bool, timeout: int) -> None:
            self.assertTrue(check and timeout > 0)
            self.assertEqual(args[0], "/usr/bin/curl")
            self.assertTrue(args[-1].startswith("https://github.com/openai/codex/releases/"))
            shutil.copyfile(source, args[args.index("--output") + 1])

        self.download.side_effect = fetch
        with (
            patch.object(cli, "_SHA256", hashlib.sha256(source.read_bytes()).hexdigest()),
            patch.object(cli, "_BINARY_SHA256", hashlib.sha256(content).hexdigest()),
        ):
            cli.install_codex()
            self.assertTrue(cli.codex_available())
            self.assertEqual(self.target.stat().st_mode & 0o777, 0o700)
            self.assertEqual(self.target.read_bytes(), content)
            cli.install_codex()
            cli.add_codex_to_path()
            cli.add_codex_to_path()
            self.assertEqual(os.environ["PATH"].split(os.pathsep).count(str(self.target.parent)), 1)
            self.assertEqual(shutil.which("codex"), str(self.target))
            self.assertEqual(os.environ.get("CODEX_HOME"), before)
            self.download.assert_called_once()

    def test_bad_digest_or_network_failure_leaves_no_executable(self) -> None:
        self.download.side_effect = subprocess.TimeoutExpired("curl", 310)
        with self.assertRaisesRegex(ValueError, "подключение"):
            cli.install_codex()
        with (
            patch.object(cli, "_download", side_effect=lambda path: path.write_bytes(b"broken")),
            self.assertRaisesRegex(ValueError, "Контрольная сумма"),
        ):
            cli.install_codex()
        self.assertEqual(list(self.target.parent.iterdir()), [])
        self.assertFalse(cli.codex_available())

    def test_refuses_link_and_never_touches_existing_installation(self) -> None:
        self.target.parent.mkdir(mode=0o700, parents=True)
        other = self.home / "existing"
        other.write_bytes(b"keep")
        self.target.symlink_to(other)
        with self.assertRaisesRegex(ValueError, "кэша"):
            cli.install_codex()
        self.assertEqual(other.read_bytes(), b"keep")
        self.download.assert_not_called()
