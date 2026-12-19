"""Проверка запуска из Finder. Изолируем домашнюю папку, Chrome, сеть и сам парсер."""

import hashlib
import re
import subprocess
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

LAUNCHER = Path(__file__).resolve().parents[2] / "Настроить Reels.command"
FAKE_UV = """#!/bin/sh
set -eu
if [ "$1" = --version ]; then echo "uv 0.13.7 (build)"; exit 0; fi
test -z "${VIRTUAL_ENV:-}${UV_ACTIVE:-}${UV_PROJECT:-}${UV_WORKING_DIR:-}"
test "$UV_PROJECT_ENVIRONMENT" = "$PWD/.venv-setup"
echo "$@" > "$HOME/sync"
mkdir -p .venv-setup/bin
echo '#!/bin/sh' > .venv-setup/bin/reels
echo 'echo "$@" >> "$HOME/start"' >> .venv-setup/bin/reels
chmod +x .venv-setup/bin/reels
"""


@unittest.skipUnless(Path("/bin/zsh").exists(), "Нужен zsh")
class LauncherTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())) / "Личная папка"
        self.project = self.home / "Папка проекта"
        (self.project / "src/reels").mkdir(parents=True)
        for name in ("pyproject.toml", "uv.lock"):
            (self.project / name).touch()
        self.launcher = self.project / LAUNCHER.name
        self.chrome = self.home / "Google Chrome"
        self.uv = self.home / ".local/bin/uv"
        self.program(self.chrome, "exit 1")
        self.script = LAUNCHER.read_text().replace(
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", str(self.chrome)
        )
        self.script = self.script.replace("/usr/bin/uname -m", "echo arm64")
        self.script = self.script.replace("/usr/bin/sw_vers -productVersion", "echo 14.0")
        self.script = self.script.replace("/usr/bin/open", 'echo "website"')
        self.script = self.script.replace("/usr/bin/curl", '"$HOME/download"')
        self.script = self.script.replace("/opt/homebrew/bin /usr/local/bin /opt/local/bin", "")
        self.program(
            self.home / "download",
            'echo "$@" >> "$HOME/url"\ncp "$HOME/fixture.tar.gz" uv.tar.gz',
        )

    @staticmethod
    def program(path: Path, code: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("#!/bin/sh\n" + code)
        path.chmod(0o700)

    def launch(self, answer: str = "", *args: str) -> subprocess.CompletedProcess[str]:
        self.launcher.write_text(self.script)
        return subprocess.run(
            ["/bin/zsh", "-f", str(self.launcher), *args],
            env={
                "HOME": str(self.home),
                "PATH": "/usr/bin:/bin",
                "VIRTUAL_ENV": str(self.project / ".venv"),
                "UV_PROJECT_ENVIRONMENT": str(self.project / ".venv"),
                "UV_ACTIVE": "1",
                "UV_PROJECT": str(self.home),
                "UV_WORKING_DIR": str(self.home),
            },
            input=answer,
            cwd=self.home,
            timeout=10,
            capture_output=True,
            encoding="utf-8",
        )

    def test_isolated_sync_and_setup_from_unrelated_directory(self) -> None:
        self.assertTrue(LAUNCHER.stat().st_mode & 0o111)
        self.program(self.uv, FAKE_UV)
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.home / "sync").read_text().strip(),
            "sync --locked --no-dev --extra probe --extra media --python 3.13",
        )
        self.assertEqual((self.home / "start").read_text(), "setup\n")
        self.assertFalse((self.project / ".venv").exists())
        self.assertFalse((self.home / "url").exists())

    def test_prepare_checks_installation_then_normal_launch_reuses_environment(self) -> None:
        self.program(self.uv, FAKE_UV)
        result = self.launch("", "--prepare")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("sync --locked --no-dev", (self.home / "sync").read_text())
        self.assertEqual((self.home / "start").read_text(), "setup --check-installation\n")
        marker = self.project / ".venv-setup/installed"
        marker.touch()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(marker.exists())
        self.assertEqual((self.home / "start").read_text(), "setup --check-installation\nsetup\n")
        self.assertFalse((self.home / "url").exists())

    def test_rejects_all_other_arguments_before_installation(self) -> None:
        self.program(self.uv, FAKE_UV)
        for args in (("",), ("--check-installation",), ("--prepare", "--prepare"), ("--", "x")):
            with self.subTest(args=args):
                result = self.launch("да\n", *args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--prepare", result.stderr)
        self.assertFalse((self.home / "sync").exists())
        self.assertFalse((self.home / "start").exists())
        self.assertFalse((self.home / "url").exists())

    def test_failed_installation_cannot_open_wizard_or_report_success(self) -> None:
        self.program(self.uv, FAKE_UV + "exit 1\n")
        self.assertNotEqual(self.launch("", "--prepare").returncode, 0)
        self.assertFalse((self.home / "start").exists())
        self.program(self.uv, FAKE_UV + "echo 'exit 42' >> .venv-setup/bin/reels\n")
        self.assertEqual(self.launch("", "--prepare").returncode, 42)
        self.assertEqual((self.home / "start").read_text(), "setup --check-installation\n")

    def test_explicit_download_and_cache_for_intel(self) -> None:
        self.script = self.script.replace("echo arm64", "echo x86_64")
        self.program(self.uv, 'echo "uv 0.7.0"')
        binary = self.home / "fake"
        self.program(binary, FAKE_UV)
        archive = self.home / "fixture.tar.gz"
        with tarfile.open(archive, "w:gz") as out:
            out.add(binary, "uv-x86_64-apple-darwin/uv")
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.script = re.sub("digest=[a-f0-9]{64}", "digest=" + checksum, self.script)
        for answer in ("да\n", ""):
            result = self.launch(answer)
            self.assertEqual(result.returncode, 0, result.stderr)
        downloads = (self.home / "url").read_text().splitlines()
        self.assertEqual(len(downloads), 1)
        self.assertTrue(downloads[0].endswith("/0.13.7/uv-x86_64-apple-darwin.tar.gz"))
        self.assertIn("--no-install-package onnxruntime", (self.home / "sync").read_text())
        self.assertEqual((self.home / "start").read_text(), "setup\nsetup\n")

    def test_declined_download_and_invalid_archive_cannot_install_or_launch(self) -> None:
        self.assertNotEqual(self.launch("нет\n").returncode, 0)
        self.assertFalse((self.home / "url").exists())
        (self.home / "fixture.tar.gz").write_bytes(b"damaged")
        rejected = self.launch("y\n")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Контрольная сумма", rejected.stderr)
        self.assertIn("/uv-aarch64-apple-darwin.tar.gz", (self.home / "url").read_text())
        self.assertFalse((self.home / "start").exists())
        self.assertFalse(list(self.home.rglob(".download.*")))

    def test_missing_chrome_and_linked_environment_stop_before_sync(self) -> None:
        self.program(self.uv, FAKE_UV)
        self.chrome.unlink()
        self.assertNotIn("website", self.launch().stdout)
        self.assertIn("website https://www.google.com/chrome/", self.launch("y\n").stdout)
        self.program(self.chrome, "exit 1")
        (self.project / ".venv-setup").symlink_to(self.home)
        self.assertNotEqual(self.launch().returncode, 0)
        self.assertFalse((self.home / "sync").exists())
