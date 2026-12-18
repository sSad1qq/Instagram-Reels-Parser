"""Блокировки освобождаются системой и при аварийном завершении процесса."""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def process_lock(path: Path, busy: Exception | None = None) -> Iterator[None]:
    with path.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise busy or ValueError("Процесс уже запущен") from None
        yield


def collector_active(data: Path) -> bool:
    # Общая блокировка профиля не отличает тестовую партию от рабочей.
    return lock_active(data / "collector.active")


def lock_active(path: Path) -> bool:
    try:
        with path.open("r") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False
