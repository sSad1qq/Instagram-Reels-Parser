"""Публикация комплекта на одном диске до регистрации в SQLite."""

import os
import re
import shutil
from collections.abc import Callable
from hashlib import file_digest, sha256
from pathlib import Path
from time import time

from reels.application.collector import Artifact, CollectionPaused, MediaFile
from reels.private import is_link, make_private, private_mkdir

_RESERVE = 256 * 1024 * 1024
_NAME = re.compile(r"[0-9a-f]{32}")


def media_directory(root: Path) -> Path:
    folder = root / "artifacts"
    if is_link(folder):
        raise ValueError("Каталог файлов не должен быть ссылкой")
    private_mkdir(folder, exist_ok=True)
    return folder


def _path(folder: Path, capture_id: str, number: int) -> Path:
    if not _NAME.fullmatch(capture_id):
        raise ValueError("Неизвестный идентификатор записи")
    group = folder / capture_id
    path = group / ("video.webm" if number == 0 else f"{number}.jpg")
    if is_link(folder) or is_link(group) or is_link(path):
        raise ValueError("Ссылка вместо файла захвата")
    return path


def locate_file(folder: Path, capture_id: str, file: Artifact) -> Path:
    """Для списка проверяем наличие и размер, для выдачи вызываем verify_file."""
    path = _path(folder, capture_id, file.number)
    if not path.is_file() or path.stat().st_size != file.size:
        raise ValueError("Нет файла захвата или изменился его размер")
    return path


def verify_file(folder: Path, capture_id: str, file: Artifact) -> Path:
    path = locate_file(folder, capture_id, file)
    with path.open("rb") as stream:
        if file_digest(stream, "sha256").hexdigest() != file.checksum:
            raise ValueError("Не совпала контрольная сумма файла")
    return path


def cleanup_files(
    folder: Path, key: str, items: list[Artifact], *, resuming: bool
) -> tuple[Path, list[Path]]:
    """Не трогаем чужие файлы, ссылки и изменившиеся данные. Допускаем прерванное удаление."""
    group = _path(folder, key, 0).parent
    expected = {_path(folder, key, item.number): item for item in items}
    if resuming and not group.exists():
        return group, []
    actual = set(group.iterdir())
    if actual - expected.keys() or (not resuming and actual != expected.keys()):
        raise ValueError("Состав каталога отличается от реестра")
    return group, [verify_file(folder, key, expected[path]) for path in actual]


def check_space(folder: Path, required: int = 0) -> None:
    if shutil.disk_usage(folder).free < _RESERVE + required:
        raise CollectionPaused("Мало свободного места на диске")


def publish(folder: Path, capture_id: str, files: tuple[MediaFile, ...]) -> list[Artifact]:
    target = _path(folder, capture_id, 0).parent
    staging = folder / (capture_id + ".part")
    private_mkdir(staging)
    try:
        info = []
        for file in files:
            path = staging / _path(folder, capture_id, file.number).name
            with path.open("xb") as stream:
                make_private(path, fd=stream.fileno())
                stream.write(file.data)
                stream.flush()
                os.fsync(stream.fileno())
            checksum = sha256(file.data).hexdigest()
            if sha256(path.read_bytes()).hexdigest() != checksum:
                raise OSError("Ошибка записи файла захвата")
            info.append(Artifact(file.number, file.time_ms, len(file.data), checksum))
        staging.rename(target)
        return info
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def recover_files(folder: Path, registered: Callable[[str], bool]) -> int:
    """Вызывать под блокировкой сборщика. Учитываем и недавние незавершённые файлы."""
    if is_link(folder):
        raise ValueError("Каталог файлов не должен быть ссылкой")
    total = 0
    before = time() - 86400
    for group in folder.iterdir():
        key = group.name.removesuffix(".part")
        if not _NAME.fullmatch(key) or is_link(group) or not group.is_dir():
            continue
        contents = list(group.iterdir())
        if (
            group.stat().st_mtime < before
            and not registered(key)
            and all(
                re.fullmatch(r"[1-6]\.jpg|video\.webm", f.name) and not is_link(f) and f.is_file()
                for f in contents
            )
        ):
            shutil.rmtree(group)
        else:
            total += sum(f.stat().st_size for f in contents if not is_link(f) and f.is_file())
    return total
