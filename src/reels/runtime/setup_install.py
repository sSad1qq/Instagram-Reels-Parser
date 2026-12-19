"""Локальная копия Codex CLI для мастера. Не меняет профиль оболочки и вход Codex."""

import hashlib
import os
import platform
import shutil
import stat
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

# Релиз openai/codex, тег rust-v0.177.4. Проверяем архив до чтения tar и отдельный файл.
_VERSION = "0.177.4"
_MEMBER = "codex-aarch64-apple-darwin"
_URL = f"https://github.com/openai/codex/releases/download/rust-v{_VERSION}/{_MEMBER}.tar.gz"
_SHA256 = "3e43ec65bf306ff632639c68dda3be8569abae488898e5ac32fd33ddaf0338f1"
_BINARY_SHA256 = "6d04966587a2a8e4673cb93d1e2ea42c750b272b30abfa03c69e70a32012dd53"


def _directory() -> Path:
    return Path.home() / "Library/Caches/instagram-reels-parser" / f"codex-{_VERSION}"


def _digest(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _private(directory: Path) -> bool:
    info = directory.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077


def _cached() -> bool:
    folder = _directory()
    binary = folder / "codex"
    try:
        return (
            _private(folder)
            and stat.S_ISREG(binary.lstat().st_mode)
            and os.access(binary, os.X_OK)
            and _digest(binary) == _BINARY_SHA256
        )
    except OSError:
        return False


def codex_available() -> bool:
    return shutil.which("codex") is not None or _cached()


def add_codex_to_path() -> None:
    if shutil.which("codex") is None and _cached():
        path = os.environ.get("PATH") or os.defpath
        os.environ["PATH"] = path + os.pathsep + str(_directory())


def _download(archive: Path) -> None:
    try:
        subprocess.run(
            [
                "/usr/bin/curl",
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
                _URL,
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
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise ValueError("Автоматическая установка Codex CLI доступна на Mac с чипом Apple.")
    folder = _directory()
    target = folder / "codex"
    try:
        folder.mkdir(parents=True, mode=0o700, exist_ok=True)
        if not _private(folder) or target.is_symlink() or target.exists():
            raise ValueError("Проверьте папку кэша Codex для Reels. Установите CLI вручную.")
        with TemporaryDirectory(dir=folder) as temp:
            archive = Path(temp) / "download.tar.gz"
            _download(archive)
            if _digest(archive) != _SHA256:
                raise ValueError("Контрольная сумма архива Codex не совпала. Повторите загрузку.")
            binary = Path(temp) / "codex"
            with tarfile.open(archive, "r:gz") as package:
                entry = package.getmember(_MEMBER)
                if not entry.isfile() or (source := package.extractfile(entry)) is None:
                    raise ValueError("В архиве отсутствует исполняемый файл Codex.")
                with source, binary.open("xb") as out:
                    shutil.copyfileobj(source, out)
            if _digest(binary) != _BINARY_SHA256:
                raise ValueError("Не удалось проверить файл Codex CLI. Повторите загрузку.")
            binary.chmod(0o700)
            target.hardlink_to(binary)  # Не заменяем файл, появившийся во время загрузки.
    except (KeyError, tarfile.TarError, EOFError):
        raise ValueError("Не удалось распаковать Codex CLI. Повторите загрузку.") from None
    except OSError:
        raise ValueError(
            "Не удалось установить Codex CLI. Проверьте место на диске и права."
        ) from None
