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
cat > .venv-setup/bin/python <<'END'
#!/bin/sh
echo "$@" >> "$HOME/browser"
test ! -f "$HOME/browser-failed"
END
chmod +x .venv-setup/bin/reels .venv-setup/bin/python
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

    def launch(self, *args: str, mac_app: bool = False) -> subprocess.CompletedProcess[str]:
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
                **({"REELS_MAC_APP": "1"} if mac_app else {}),
            },
            stdin=subprocess.DEVNULL,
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
        self.assertNotIn("REELS_STAGE", result.stdout)
        self.assertEqual(
            (self.home / "sync").read_text().strip(),
            "sync --locked --no-dev --extra probe --extra media --python 3.13",
        )
        self.assertEqual((self.home / "start").read_text(), "setup\n")
        self.assertFalse((self.project / ".venv").exists())
        self.assertFalse((self.home / "url").exists())
        self.assertFalse((self.home / "browser").exists())

    def test_mac_app_only_reports_stages_during_preparation_and_launch(self) -> None:
        self.chrome.unlink()
        self.uv_archive("aarch64")
        result = self.launch("--prepare", mac_app=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            result.stdout.splitlines(),
            ["REELS_STAGE python", "REELS_STAGE browser", "REELS_STAGE check"],
        )
        self.assertEqual((self.home / "start").read_text(), "setup --check-installation\n")
        self.assertTrue((self.home / "browser").exists())
        result = self.launch(mac_app=True)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertEqual(
            result.stdout.splitlines(),
            ["REELS_STAGE python", "REELS_STAGE browser", "REELS_STAGE start"],
        )

    def test_mac_app_rejects_failed_setup_without_exposing_diagnostics(self) -> None:
        self.program(self.uv, FAKE_UV + 'echo "$HOME"\necho private-token >&2\nexit 1\n')
        result = self.launch("--prepare", mac_app=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stderr, "")
        self.assertNotIn("private-token", result.stdout)
        self.assertNotIn(str(self.home), result.stdout)
        self.assertIn("REELS_ERROR Не удалось подготовить окружение", result.stdout)
        self.assertFalse((self.home / "start").exists())
        self.program(self.uv, FAKE_UV + "echo 'exit 42' >> .venv-setup/bin/reels\n")
        result = self.launch("--prepare", mac_app=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("REELS_ERROR Reels не прошёл проверку", result.stdout)
        self.assertNotIn("REELS_STAGE start", result.stdout)

    def test_prepare_checks_installation_then_normal_launch_reuses_environment(self) -> None:
        self.program(self.uv, FAKE_UV)
        result = self.launch("--prepare")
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
                result = self.launch(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("--prepare", result.stderr)
        self.assertFalse((self.home / "sync").exists())
        self.assertFalse((self.home / "start").exists())
        self.assertFalse((self.home / "url").exists())

    def test_failed_installation_cannot_open_wizard_or_report_success(self) -> None:
        self.program(self.uv, FAKE_UV + "exit 1\n")
        self.assertNotEqual(self.launch("--prepare").returncode, 0)
        self.assertFalse((self.home / "start").exists())
        self.program(self.uv, FAKE_UV + "echo 'exit 42' >> .venv-setup/bin/reels\n")
        self.assertEqual(self.launch("--prepare").returncode, 42)
        self.assertEqual((self.home / "start").read_text(), "setup --check-installation\n")

    def uv_archive(self, architecture: str) -> None:
        binary = self.home / "fake"
        self.program(binary, FAKE_UV)
        archive = self.home / "fixture.tar.gz"
        with tarfile.open(archive, "w:gz") as out:
            out.add(binary, f"uv-{architecture}-apple-darwin/uv")
        checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.script = re.sub("digest=[a-f0-9]{64}", "digest=" + checksum, self.script)

    def test_automatic_download_and_cache_for_intel(self) -> None:
        self.script = self.script.replace("echo arm64", "echo x86_64")
        self.program(self.uv, 'echo "uv 0.7.0"')
        self.uv_archive("x86_64")
        for _ in range(2):
            result = self.launch()
            self.assertEqual(result.returncode, 0, result.stderr)
        downloads = (self.home / "url").read_text().splitlines()
        self.assertEqual(len(downloads), 1)
        self.assertTrue(downloads[0].endswith("/0.13.7/uv-x86_64-apple-darwin.tar.gz"))
        self.assertIn("--no-install-package onnxruntime", (self.home / "sync").read_text())
        self.assertEqual((self.home / "start").read_text(), "setup\nsetup\n")

    def test_fresh_mac_downloads_uv_and_browser_without_terminal_input(self) -> None:
        self.chrome.unlink()
        self.uv_archive("aarch64")
        result = self.launch("--prepare")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("[да/Нет]", result.stdout)
        self.assertIn("/uv-aarch64-apple-darwin.tar.gz", (self.home / "url").read_text())
        self.assertEqual(
            (self.home / "browser").read_text().strip(),
            "-I -m playwright install --no-shell --no-remove chromium",
        )
        self.assertEqual((self.home / "start").read_text(), "setup --check-installation\n")

    def test_invalid_archive_cannot_install_or_launch(self) -> None:
        (self.home / "fixture.tar.gz").write_bytes(b"damaged")
        rejected = self.launch()
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("Контрольная сумма", rejected.stderr)
        self.assertIn("/uv-aarch64-apple-darwin.tar.gz", (self.home / "url").read_text())
        self.assertFalse((self.home / "start").exists())
        self.assertFalse(list(self.home.rglob(".download.*")))

    def test_browser_failure_stops_installation_and_retry_opens_wizard(self) -> None:
        self.program(self.uv, FAKE_UV)
        self.chrome.unlink()
        failure = self.home / "browser-failed"
        failure.touch()
        result = self.launch("--prepare")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Не удалось подготовить браузер", result.stderr)
        self.assertFalse((self.home / "start").exists())
        failure.unlink()
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "start").read_text(), "setup\n")

    def test_linked_environment_stops_before_sync(self) -> None:
        self.program(self.uv, FAKE_UV)
        (self.project / ".venv-setup").symlink_to(self.home)
        self.assertNotEqual(self.launch().returncode, 0)
        self.assertFalse((self.home / "sync").exists())
