"""Локальная копия Codex CLI для мастера. Не меняет профиль оболочки и вход Codex."""

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.codex import cli
from reels.private import is_link, is_private, make_private, private_mkdir

# Релиз openai/codex, тег rust-v0.177.4. Проверяем архив до чтения tar и отдельный файл.
_VERSION = "0.177.4"
_MEMBER = "codex-aarch64-apple-darwin"
_URL = f"https://github.com/openai/codex/releases/download/rust-v{_VERSION}/{_MEMBER}.tar.gz"
_SHA256 = "3e43ec65bf306ff632639c68dda3be8569abae488898e5ac32fd33ddaf0338f1"
_BINARY_SHA256 = "6d04966587a2a8e4673cb93d1e2ea42c750b272b30abfa03c69e70a32012dd53"
_WIN_MEMBER = "codex-x86_64-pc-windows-msvc.exe"
_WIN_URL = (
    "https://github.com/openai/codex/releases/download/"
    f"rust-v{cli.WINDOWS_VERSION}/{_WIN_MEMBER}.tar.gz"
)
_WIN_SHA256 = "16a0ee67afa1a9bbf5efe294784ea35ebcc655485a5d903d310374b74065d6b3"


def _directory() -> Path:
    if sys.platform == "win32":
        return cli.windows_binary().parent
    return Path.home() / "Library/Caches/instagram-reels-parser" / f"codex-{_VERSION}"


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


@lru_cache(maxsize=1)
def _windows_cache(path: Path, size: int, modified: int, inode: int) -> bool:
    # Браузер регулярно запрашивает состояние. Перед запуском файл проверяется заново.
    return cli.executable() is not None


def _cached() -> bool:
    folder = _directory()
    binary = folder / "codex"
    try:
        if sys.platform == "win32":
            binary = folder / "codex.exe"
            info = binary.lstat()
            return _windows_cache(binary, info.st_size, info.st_mtime_ns, info.st_ino)
        return (
            is_private(folder, directory=True)
            and stat.S_ISREG(binary.lstat().st_mode)
            and os.access(binary, os.X_OK)
            and _digest(binary) == _BINARY_SHA256
        )
    except OSError:
        return False


def codex_available() -> bool:
    if sys.platform == "win32":
        return _cached()
    return shutil.which("codex") is not None or _cached()


def add_codex_to_path() -> None:
    if sys.platform == "win32":
        return  # В Windows передаём абсолютный путь к проверенному файлу.
    if shutil.which("codex") is None and _cached():
        path = os.environ.get("PATH") or os.defpath
        os.environ["PATH"] = path + os.pathsep + str(_directory())


def _download(archive: Path) -> None:
    windows = sys.platform == "win32"
    curl = str(Path(os.environ["SystemRoot"]) / "System32/curl.exe") if windows else "/usr/bin/curl"
    try:
        subprocess.run(
            [
                curl,
                "-q",
                "--fail",
                "--silent",
                "--location",
                "--proto",
                "=https",
                "--proto-redir",
                "=https",
                "--connect-timeout",
                "15",
                "--max-time",
                "300",
                "--output",
                str(archive),
                _WIN_URL if windows else _URL,
            ],
            check=True,
            timeout=310,
        )
    except (OSError, subprocess.SubprocessError):
        raise ValueError("Не удалось скачать Codex CLI с GitHub. Проверьте подключение.") from None


def install_codex() -> None:
    """Вызывать только после согласия пользователя на загрузку."""
    if codex_available():
        return
    windows = sys.platform == "win32"
    if not (
        (windows and platform.machine().lower() in ("amd64", "x86_64"))
        or (sys.platform == "darwin" and platform.machine() == "arm64")
    ):
        raise ValueError(
            "Автоматическая установка Codex доступна на Windows x64 и Mac с чипом Apple."
        )
    folder = _directory()
    target = folder / ("codex.exe" if windows else "codex")
    try:
        if is_link(folder.parent) or is_link(folder):
            raise ValueError("Каталог кэша Codex не должен быть ссылкой.")
        private_mkdir(folder, parents=True, exist_ok=True)
        if not is_private(folder, directory=True) or is_link(target) or target.exists():
            raise ValueError("Проверьте папку кэша Codex для Reels. Установите CLI вручную.")
        with TemporaryDirectory(dir=folder) as temp:
            make_private(Path(temp), directory=True)
            archive = Path(temp) / "download.tar.gz"
            _download(archive)
            if _digest(archive) != (_WIN_SHA256 if windows else _SHA256):
                raise ValueError("Контрольная сумма архива Codex не совпала. Повторите загрузку.")
            binary = Path(temp) / target.name
            with tarfile.open(archive, "r:gz") as package:
                entry = package.getmember(_WIN_MEMBER if windows else _MEMBER)
                if not entry.isfile() or (source := package.extractfile(entry)) is None:
                    raise ValueError("В архиве отсутствует исполняемый файл Codex.")
                with source, binary.open("xb") as out:
                    make_private(binary, fd=out.fileno())
                    shutil.copyfileobj(source, out)
            if _digest(binary) != (cli.WINDOWS_BINARY_SHA256 if windows else _BINARY_SHA256):
                raise ValueError("Не удалось проверить файл Codex CLI. Повторите загрузку.")
            if windows and os.name == "nt":
                from reels.adapters.codex.windows import allow_execution

                allow_execution(binary)
            elif not windows:
                binary.chmod(0o700)
            target.hardlink_to(binary)  # Не заменяем файл, появившийся во время загрузки.
    except (KeyError, tarfile.TarError, EOFError):
        raise ValueError("Не удалось распаковать Codex CLI. Повторите загрузку.") from None
    except OSError:
        raise ValueError(
            "Не удалось установить Codex CLI. Проверьте место на диске и права."
        ) from None
