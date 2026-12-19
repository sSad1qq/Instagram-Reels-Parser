"""Установка и обновление на временном Mac. Сеть и сам парсер заменены заглушками."""

import os
import plistlib
import subprocess
import sys
import tarfile
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

INSTALLER = Path(__file__).resolve().parents[2] / "Install Reels.command"
FIRST = "a1" * 20
SECOND = "b2" * 32


class DistributionTests(unittest.TestCase):
    def test_download_contains_only_reels_app_with_current_installer(self) -> None:
        contents = "Reels.app/Contents/"
        launcher = contents + "MacOS/Reels"
        with ZipFile(INSTALLER.with_name("Install-Reels-Mac.zip")) as archive:
            names = archive.namelist()
            self.assertEqual(len(names), len(set(names)))
            for name in names:
                self.assertTrue(name.startswith("Reels.app/"), name)
                self.assertNotIn("..", name.split("/"))
            info = plistlib.loads(archive.read(contents + "Info.plist"))
            self.assertEqual(info["CFBundleExecutable"], "Reels")
            self.assertEqual(info["CFBundlePackageType"], "APPL")
            self.assertTrue(archive.getinfo(launcher).external_attr >> 16 & 0o111)
            # Mach-O 64 бит или универсальный бинарник.
            self.assertIn(
                archive.read(launcher)[:4],
                (b"\xcf\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xca\xfe\xba\xbf"),
            )
            self.assertEqual(
                archive.read(contents + "Resources/Install.command"), INSTALLER.read_bytes()
            )


CURL = """#!/bin/sh
set -eu
remote="$HOME/remote"
while [ "$#" -gt 1 ]; do
    if [ "$1" = -o ]; then shift; target=$1; fi
    shift
done
echo "$1" >> "$HOME/requests"
sha=$(cat "$remote/head")
case "$1" in
    https://api.github.com/repos/sSad1qq/Instagram-Reels-Parser/commits/main)
        test ! -f "$remote/offline" || exit 7
        echo "$sha" > "$target"
        ;;
    https://raw.githubusercontent.com/sSad1qq/Instagram-Reels-Parser/"$sha"/Install%20Reels.command)
        cp "$remote/Install Reels.command" "$target"
        ;;
    https://codeload.github.com/sSad1qq/Instagram-Reels-Parser/tar.gz/"$sha")
        if [ -f "$remote/interrupt" ]; then
            echo partial > "$target"
            exit 18
        fi
        cp "$remote/$sha.tar.gz" "$target"
        ;;
    *) echo "Unexpected request" >&2; exit 97 ;;
esac
"""

PREPARE = """#!/bin/sh
set -eu
test "$*" = --prepare
cd "$(dirname "$0")"
echo "prepare $(cat src/reels/revision)" >> "$HOME/actions"
mkdir -p .venv-setup/bin
pwd -P > .venv-setup/path
cat > .venv-setup/bin/reels <<'END'
#!/bin/sh
set -eu
cd "$(dirname "$0")/../.."
test "$(pwd -P)" = "$(cat .venv-setup/path)"
case "$*" in
    "setup --check-installation")
        echo "check $(cat src/reels/revision)" >> "$HOME/actions"
        if [ -f src/reels/broken ] && [ "${REELS_MAC_APP:-}" = 1 ]; then
            echo "REELS_ERROR Не удалось проверить версию."
        fi
        test ! -f src/reels/broken
        ;;
    setup) echo "run $(cat src/reels/revision)" >> "$HOME/actions" ;;
    *) exit 98 ;;
esac
END
chmod +x .venv-setup/bin/reels
echo "Оставьте Терминал открытым в папке $HOME"
if [ "${REELS_MAC_APP:-}" = 1 ]; then echo "REELS_STAGE check"; fi
exec .venv-setup/bin/reels setup --check-installation
"""


@unittest.skipUnless(Path("/bin/zsh").is_file(), "Нужен zsh")
class InstallerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(TemporaryDirectory())).resolve() / "Тест Reels"
        self.icon = self.home / "Desktop/Запустить Reels.command"
        self.script = self.home / "Downloads" / INSTALLER.name
        self.remote = self.home / "remote"
        self.support = self.home / "Library/Application Support"
        self.app = self.support / "instagram-reels-parser-app"
        for folder in (self.script.parent, self.icon.parent, self.remote, self.home / "tmp"):
            folder.mkdir(parents=True)
        self.files = [
            self.support / "instagram-reels-parser" / name
            for name in (
                "runtime.toml",
                "reels.sqlite3",
                "chrome/Default/Cookies",
                "telegram.json",
                "trials/bot06/reels.sqlite3",
                "artifacts/1/video.webm",
            )
        ]
        self.files.append(self.support / "instagram-reels-parser-codex/auth.json")
        for path in self.files:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("личный файл " + str(path.relative_to(self.home)))
            path.chmod(0o600)
        self.addCleanup(self.assert_personal_data_preserved)
        self.program(self.home / "fetch", CURL)
        installer = INSTALLER.read_text()
        self.assertIn("/usr/bin/curl", installer)
        installer = installer.replace("/usr/bin/curl", '"$HOME/fetch"')
        installer = installer.replace("/usr/bin/open", "/usr/bin/false")
        self.program(self.script, installer)
        self.program(self.remote / INSTALLER.name, installer)
        self.publish(FIRST)

    @staticmethod
    def program(path: Path, code: str) -> None:
        path.write_text(code)
        path.chmod(0o700)

    def publish(self, sha: str, *, broken: bool = False) -> None:
        (self.remote / "head").write_text(sha + "\n")
        project = self.remote / f"Instagram-Reels-Parser-{sha}"
        runtime = project / "src/reels/runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        for name in ("uv.lock", "pyproject.toml", "LICENSE", "README.md"):
            (project / name).write_text("fixture\n")
        for name in ("setup_web.py", "setup_check.py"):
            (runtime / name).write_text("# fixture\n")
        (project / ".python-version").write_text("3.13\n")
        (project / "src/reels/revision").write_text(sha)
        if broken:
            (project / "src/reels/broken").touch()
        self.program(project / INSTALLER.name, (self.remote / INSTALLER.name).read_text())
        self.program(project / "Настроить Reels.command", PREPARE)
        with tarfile.open(self.remote / f"{sha}.tar.gz", "w:gz") as archive:
            archive.add(project, arcname=project.name)

    def assert_personal_data_preserved(self) -> None:
        for path in self.files:
            self.assertEqual(path.read_text(), "личный файл " + str(path.relative_to(self.home)))
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def launch(
        self, script: Path, *args: str, success: bool = True, mac_app: bool = False
    ) -> list[str]:
        self.assertTrue(script.resolve().is_relative_to(self.home))
        self.assertTrue(os.access(script, os.X_OK), script)
        result = subprocess.run(
            ["/bin/zsh", "-f", script, *args],
            cwd=self.home / "tmp",
            env={
                "HOME": str(self.home),
                "TMPDIR": str(self.home / "tmp"),
                "PATH": "/usr/bin:/bin",
                "LANG": "en_US.UTF-8",
                **({"REELS_MAC_APP": "1"} if mac_app else {}),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            timeout=15,
        )
        self.assertEqual(result.returncode, 0 if success else 1, result.stdout + result.stderr)
        if mac_app:
            self.assertEqual(result.stderr, "")
            self.assertNotIn(str(self.home), result.stdout)
            self.assertNotIn(".command", result.stdout)
        else:
            self.assertNotIn("REELS_STAGE", result.stdout)
        return result.stdout.splitlines()

    def lines(self, name: str) -> list[str]:
        path = self.home / name
        return path.read_text().splitlines() if path.exists() else []

    def versions(self, sha: str) -> list[Path]:
        return sorted((self.app / "versions").glob(sha + ".*"))

    def runs(self) -> list[str]:
        return [s[4:] for s in self.lines("actions") if s.startswith("run ")]

    def test_mac_app_stages_update_fallback_and_rollback_without_shortcuts(self) -> None:
        self.assertEqual(
            self.launch(self.script, mac_app=True),
            [
                "REELS_STAGE update",
                "REELS_STAGE download",
                "REELS_STAGE check",
                "REELS_STAGE start",
            ],
        )
        self.assertFalse((self.app / INSTALLER.name).exists())
        self.assertFalse(self.icon.is_symlink())
        self.assertFalse(self.icon.exists())
        self.publish(SECOND)
        self.launch(self.script, mac_app=True)
        (self.remote / "offline").touch()
        self.assertEqual(
            self.launch(self.script, mac_app=True),
            ["REELS_STAGE update", "REELS_STAGE offline", "REELS_STAGE start"],
        )
        before = self.lines("requests")
        self.assertEqual(
            self.launch(self.script, "--rollback", mac_app=True),
            ["REELS_STAGE rollback", "REELS_STAGE check", "REELS_STAGE start"],
        )
        self.assertEqual(self.lines("requests"), before)
        self.assertEqual(self.runs(), [FIRST, SECOND, SECOND, FIRST])
        self.assertFalse((self.app / INSTALLER.name).exists())
        self.assertFalse(list(self.icon.parent.iterdir()))
        self.assertFalse((self.home / "Applications").exists())

    def test_mac_app_preserves_existing_launchers_and_reports_failures(self) -> None:
        self.app.mkdir()
        old = self.app / INSTALLER.name
        old.write_text("Мой файл")
        self.icon.symlink_to(old)
        (self.remote / "offline").touch()
        output = self.launch(self.script, success=False, mac_app=True)
        self.assertEqual(output[0], "REELS_STAGE update")
        self.assertTrue(output[-1].startswith("REELS_ERROR Не удалось установить Reels"))
        self.assertEqual(self.runs(), [])
        (self.remote / "offline").unlink()
        self.launch(self.script, mac_app=True)
        self.publish(SECOND)
        self.launch(self.script, mac_app=True)
        self.assertEqual(self.runs(), [FIRST, SECOND])
        self.assertEqual(old.read_text(), "Мой файл")
        self.assertEqual(self.icon.readlink(), old)

    def test_mac_app_rejects_concurrent_installation_before_network(self) -> None:
        if sys.platform == "win32":
            self.skipTest("Блокировка zsh требует POSIX")
        import fcntl

        self.app.mkdir()
        with (self.app / "install.lock").open("a") as lock:
            fcntl.lockf(lock, fcntl.LOCK_EX)
            output = self.launch(self.script, mac_app=True, success=False)
        self.assertEqual(output, ["REELS_ERROR Установка или мастер Reels уже открыты."])
        self.assertFalse(self.lines("requests"))

    def test_mac_app_failed_preparation_reports_reason_or_starts_last_valid_version(self) -> None:
        self.publish(SECOND, broken=True)
        output = self.launch(self.script, success=False, mac_app=True)
        self.assertEqual(output[-1], "REELS_ERROR Не удалось проверить версию.")
        self.assertFalse(self.runs())
        self.assertFalse(self.versions(SECOND))
        self.publish(FIRST)
        self.launch(self.script, mac_app=True)
        self.publish(SECOND, broken=True)
        output = self.launch(self.script, mac_app=True)
        self.assertEqual(output[-2:], ["REELS_STAGE offline", "REELS_STAGE start"])
        self.assertFalse(any(line.startswith("REELS_ERROR") for line in output))
        self.assertEqual(self.runs(), [FIRST, FIRST])

    def test_first_install_repeat_update_and_offline_rollback(self) -> None:
        self.assertTrue(INSTALLER.stat().st_mode & 0o111)
        self.launch(self.script)
        self.assertEqual(self.runs(), [FIRST])
        self.assertEqual(len(self.versions(FIRST)), 1)
        original = self.versions(FIRST)[0]
        self.assertTrue(os.access(original / ".venv-setup/bin/reels", os.X_OK))
        self.script.unlink()  # Ярлык не должен обращаться к файлу из «Загрузок».
        self.launch(self.icon)
        self.assertEqual(self.runs(), [FIRST, FIRST])
        self.assertFalse((self.home / "Applications" / self.icon.name).exists())
        self.assertEqual(self.versions(FIRST), [original])
        self.assertEqual(self.lines("actions").count("prepare " + FIRST), 1)
        self.assertEqual(sum("codeload." in url for url in self.lines("requests")), 1)

        self.publish(SECOND)
        self.launch(self.icon)
        self.assertEqual(self.runs(), [FIRST, FIRST, SECOND])
        self.assertEqual(len(self.versions(SECOND)), 1)
        self.assertTrue(original.is_dir())
        before = self.lines("requests")
        (self.remote / "offline").touch()
        self.launch(self.icon, "--rollback")
        self.assertEqual(self.runs()[-1], FIRST)
        self.assertEqual(self.lines("actions")[-2], "check " + FIRST)
        self.assertEqual(self.lines("requests"), before)
        (self.remote / "offline").unlink()
        self.launch(self.icon)  # Повторный запуск оставляет выбранную версию.
        self.assertEqual(self.runs()[-1], FIRST)
        before = self.lines("requests")
        self.launch(self.icon, "--rollback")
        self.assertEqual(self.runs()[-1], SECOND)
        self.assertEqual(self.lines("requests"), before)

    def test_first_install_cannot_start_partial_or_broken_version(self) -> None:
        (self.remote / "offline").touch()
        self.launch(self.script, success=False)
        (self.remote / "offline").unlink()
        (self.remote / "interrupt").touch()
        self.launch(self.script, success=False)
        (self.remote / "interrupt").unlink()
        self.publish(SECOND, broken=True)
        self.launch(self.script, success=False)
        self.assertIn("check " + SECOND, self.lines("actions"))
        self.assertEqual(self.runs(), [])
        self.assertFalse(self.icon.exists())
        self.publish(FIRST)
        self.launch(self.script)
        self.assertEqual(self.runs(), [FIRST])

    def test_failed_checks_and_downloads_keep_working_installation(self) -> None:
        self.launch(self.script)
        original = self.versions(FIRST)
        self.publish(SECOND)
        for failure in ("offline", "interrupt"):
            with self.subTest(failure=failure):
                marker = self.remote / failure
                marker.touch()
                self.launch(self.icon)
                marker.unlink()
        (self.remote / "head").write_text("invalid revision\n")
        before = len(self.lines("requests"))
        self.launch(self.icon)
        self.assertFalse(any("codeload." in url for url in self.lines("requests")[before:]))
        (self.remote / "head").write_text(SECOND)
        (self.remote / f"{SECOND}.tar.gz").write_bytes(b"damaged archive")
        self.launch(self.icon)
        self.publish(SECOND, broken=True)
        self.launch(self.icon)
        self.assertIn("check " + SECOND, self.lines("actions"))
        self.assertEqual(self.runs(), [FIRST] * 6)
        self.assertEqual(self.versions(FIRST), original)
        self.assertEqual(self.versions(SECOND), [])

    def test_foreign_desktop_shortcut_is_not_replaced_or_followed(self) -> None:
        foreign = self.home / "user-script"
        self.program(foreign, '#!/bin/sh\ntouch "$HOME/unexpected"\n')
        self.icon.symlink_to(foreign)
        original = foreign.read_bytes()
        self.launch(self.script)
        self.assertEqual(self.runs(), [FIRST])
        self.assertTrue(self.icon.is_symlink())
        self.assertEqual(self.icon.resolve(), foreign)
        self.assertEqual(foreign.read_bytes(), original)
        self.assertFalse((self.home / "unexpected").exists())
        backup = self.home / "Applications" / self.icon.name
        self.launch(backup)
        self.assertEqual(self.runs(), [FIRST, FIRST])

    def test_existing_unrelated_desktop_file_keeps_content_and_permissions(self) -> None:
        self.icon.write_text("личный файл")
        self.icon.chmod(0o600)
        self.launch(self.script)
        self.assertEqual(self.icon.read_text(), "личный файл")
        self.assertEqual(self.icon.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.runs(), [FIRST])

    def test_bad_rollback_preserves_current_and_third_update_removes_oldest(self) -> None:
        self.launch(self.script)
        self.launch(self.icon, "--rollback", success=False)
        self.publish(SECOND)
        self.launch(self.icon)
        first = self.versions(FIRST)[0]
        second = self.versions(SECOND)[0]
        (first / "src/reels/broken").touch()
        active = (self.app / "active").read_bytes()
        before = self.lines("requests")
        self.launch(self.icon, "--rollback", success=False)
        self.assertEqual(self.lines("requests"), before)
        self.assertEqual((self.app / "active").read_bytes(), active)
        self.assertEqual(self.runs(), [FIRST, SECOND])

        third = "c3" * 20
        self.publish(third)
        self.launch(self.icon)
        self.assertEqual(self.runs(), [FIRST, SECOND, third])
        self.assertFalse(first.exists())
        self.assertTrue(second.is_dir())
        self.assertEqual(len(self.versions(third)), 1)
