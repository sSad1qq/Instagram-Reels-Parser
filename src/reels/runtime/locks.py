"""Блокировки освобождаются системой и при аварийном завершении процесса."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from reels.private import is_link

if sys.platform == "win32":
    import msvcrt
    from importlib import import_module

    con = import_module("win32con")
    file_api = import_module("win32file")
    types = import_module("pywintypes")
    errors = import_module("winerror")

    @contextmanager
    def _acquire(fd: int, busy: Exception, shared: bool) -> Iterator[None]:
        # Область первого байта разрешена и у пустого файла. Проверки совместимы
        # между собой, но несовместимы с работающим процессом.
        handle = msvcrt.get_osfhandle(fd)
        flags = con.LOCKFILE_FAIL_IMMEDIATELY | (0 if shared else con.LOCKFILE_EXCLUSIVE_LOCK)
        offset = types.OVERLAPPED()
        try:
            file_api.LockFileEx(handle, flags, 1, 0, offset)
        except types.error as exc:
            if exc.winerror == errors.ERROR_LOCK_VIOLATION:
                raise busy from None
            raise OSError("Не удалось заблокировать файл Reels") from None
        try:
            yield
        finally:
            file_api.UnlockFileEx(handle, 1, 0, offset)

else:
    import fcntl

    @contextmanager
    def _acquire(fd: int, busy: Exception, shared: bool) -> Iterator[None]:
        mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy from None
        yield


@contextmanager
def _lock(path: Path, busy: Exception, *, shared: bool) -> Iterator[None]:
    if is_link(path):
        raise ValueError("Файл блокировки не должен быть ссылкой")
    with path.open("rb" if shared else "ab") as lock, _acquire(lock.fileno(), busy, shared):
        yield


@contextmanager
def process_lock(path: Path, busy: Exception | None = None) -> Iterator[None]:
    with _lock(path, busy or ValueError("Процесс уже запущен"), shared=False):
        yield


def collector_active(data: Path) -> bool:
    # Общая блокировка профиля не отличает тестовую партию от рабочей.
    return lock_active(data / "collector.active")


def lock_active(path: Path) -> bool:
    try:
        with _lock(path, BlockingIOError(), shared=True):
            return False
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
