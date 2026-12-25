"""Локальный запуск. Каждый дочерний процесс открывает собственную БД."""

import json
import os
import signal
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from importlib import import_module
from multiprocessing import get_context, parent_process
from multiprocessing.process import BaseProcess
from pathlib import Path
from time import monotonic, sleep, time
from types import FrameType
from uuid import uuid4

from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.runtime import event
from reels.adapters.telegram.api import TelegramError, TemporaryError
from reels.application.media import ModelUnavailable
from reels.runtime.config import Config, Location, Permissions
from reels.runtime.locks import process_lock
from reels.runtime.scheduler import Busy, tick
from reels.runtime.workers import Worker

WINDOWS_JOB = "REELS_WINDOWS_JOB"


class WindowsJob:
    """Мастер держит единственный постоянный дескриптор дерева процессов."""

    def __init__(self) -> None:
        self.name = "Local\\Reels-" + uuid4().hex
        job = import_module("win32job")
        self.events = import_module("win32event")
        self.handle = job.CreateJobObject(None, self.name)
        info = job.QueryInformationJobObject(self.handle, job.JobObjectExtendedLimitInformation)
        info["BasicLimitInformation"]["LimitFlags"] |= job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        job.SetInformationJobObject(self.handle, job.JobObjectExtendedLimitInformation, info)
        self.stop = self.events.CreateEvent(None, True, False, self.name + "-stop")

    def request_stop(self) -> None:
        self.events.SetEvent(self.stop)

    def close(self, locks_active: Callable[[], bool]) -> None:
        job = import_module("win32job")
        deadline = monotonic() + 5

        def wait() -> None:
            if monotonic() >= deadline:
                raise ValueError("Windows ещё завершает процессы Reels. Повторите проверку.")
            sleep(0.05)

        try:
            # После аварии планировщика ещё могут работать Chrome, Playwright и обработчики.
            job.TerminateJobObject(self.handle, 1)
            while True:
                info = job.QueryInformationJobObject(
                    self.handle, job.JobObjectBasicAccountingInformation
                )
                if not info["ActiveProcesses"]:
                    break
                wait()
        finally:
            self.stop.Close()
            self.handle.Close()
        # После принудительного завершения Windows освобождает LockFileEx асинхронно.
        # Перед повторным запуском проверяем и сами блокировки в пределах того же срока.
        while locks_active():
            wait()


def _windows_stop() -> Callable[[int], bool] | None:
    """Присоединяем сам Python до запуска работников, минуя оболочку venv."""
    name = os.environ.pop(WINDOWS_JOB, None) if sys.platform == "win32" else None
    if not name:
        return None
    job = import_module("win32job")
    events = import_module("win32event")
    handle = job.OpenJobObject(job.JOB_OBJECT_ASSIGN_PROCESS, False, name)
    try:
        job.AssignProcessToJobObject(handle, import_module("win32api").GetCurrentProcess())
    finally:
        handle.Close()
    stop = events.OpenEvent(import_module("win32con").SYNCHRONIZE, False, name + "-stop")

    def requested(milliseconds: int) -> bool:
        return bool(events.WaitForSingleObject(stop, milliseconds) == events.WAIT_OBJECT_0)

    return requested


def _interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _parent_running() -> bool:
    parent = parent_process()
    return parent is None or parent.is_alive()


def _wait(seconds: int) -> None:
    until = monotonic() + seconds
    while _parent_running() and (remaining := until - monotonic()) > 0:
        sleep(min(remaining, 1))


@contextmanager
def _runtime_lock(path: Path, busy: Exception | None = None) -> Iterator[None]:
    # В Windows даже читающий activity() на мгновение занимает первый байт.
    # Повторяем только захват, ни одно действие под блокировкой не повторяется.
    with ExitStack() as stack:
        deadline = monotonic() + 0.5
        while True:
            try:
                stack.enter_context(process_lock(path, Busy()))
                break
            except Busy:
                if sys.platform != "win32" or monotonic() >= deadline:
                    raise busy or ValueError("Процесс уже запущен") from None
                sleep(0.02)
        yield


def worker_loop(
    name: str, loc: Location, permissions: Permissions, run: str, *, once: bool = False
) -> str:
    worker = Worker(
        name,
        loc,
        run,
        adapt_feed=permissions.adapt_feed,
        auto_dialogues=permissions.auto_dialogues,
        apply_interests=permissions.apply_interests,
        reject_mismatches=permissions.reject_mismatches,
    )
    with ExitStack() as stack:
        stack.enter_context(_runtime_lock(loc.data / f"runtime-{name}.lock", Busy()))
        # Опрос и отправка несовместимы со сменой привязки и вторым таким же процессом.
        if name in ("bot", "sender"):
            stack.enter_context(_runtime_lock(loc.root / f"{name}.lock", Busy()))
        db = stack.enter_context(open_database(loc.database))
        if name == "collector" and permissions.adapt_feed:
            stack.enter_context(_runtime_lock(loc.data / "adaptive-feed.lock", Busy()))
            if permissions.apply_interests:
                stack.enter_context(_runtime_lock(loc.data / "apply-interests.lock", Busy()))
                if permissions.reject_mismatches:
                    stack.enter_context(_runtime_lock(loc.data / "reject-mismatches.lock", Busy()))
            event(
                db,
                run,
                name,
                "started",
                adapt_feed=1,
                apply_interests=int(permissions.apply_interests),
                reject_mismatches=int(permissions.reject_mismatches),
            )
        elif name == "sender" and permissions.auto_dialogues:
            stack.enter_context(_runtime_lock(loc.data / "auto-dialogues.lock", Busy()))
            event(db, run, name, "started", auto_dialogues=1)
        else:
            event(db, run, name, "started")
        try:
            while _parent_running():
                config = Config.load(loc.config)
                if not config.enabled(permissions)[name]:
                    return "disabled"

                def running(expected: Config = config) -> bool:
                    return _parent_running() and Config.load(loc.config) == expected

                delay = min(config.tick_seconds, 5)
                try:
                    state = worker.step(db, config, running)
                    if state in ("processed", "sent", "listening"):
                        delay = 1
                except Busy:
                    state = "busy"
                except TemporaryError as exc:
                    state = "telegram_retry"
                    delay = max(delay, exc.retry_after)
                except TelegramError:
                    state = "telegram_error"
                    delay = 60
                except ModelUnavailable:
                    state = "model_required"
                except ImportError:
                    state = "dependencies_required"
                except ValueError:
                    state = "check_inputs"
                except OSError:
                    state = "io_error"
                except sqlite3.Error:
                    state = "database_error"
                event(db, run, name, state)
                if once:
                    return state
                _wait(delay)
        finally:
            event(db, run, name, "stopped")
    return "stopped"


def _child(name: str, loc: Location, permissions: Permissions, run: str) -> None:
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, _interrupt)
    try:
        worker_loop(name, loc, permissions, run)
    except KeyboardInterrupt:
        pass
    except Busy:
        sys.exit(3)
    except Exception:
        # Не отдаём stderr сторонних библиотек в журнал или терминал.
        sys.exit(1)


def _stop(children: list[BaseProcess]) -> None:
    for child in children:
        if child.is_alive():
            child.terminate()
    deadline = monotonic() + 10
    for child in children:
        child.join(max(0, deadline - monotonic()))
        if child.is_alive():
            child.kill()
            child.join()
        child.close()


def supervise(loc: Location, permissions: Permissions) -> None:
    """Управляем только собственными дочерними процессами, без PID из файлов."""
    stop = _windows_stop()
    run = uuid4().hex
    context = get_context("spawn")
    children: dict[str, BaseProcess] = {}
    cooldown: dict[str, float] = {}
    previous: Config | None = None
    next_tick = 0.0
    with _runtime_lock(loc.data / "runtime-run.lock"), open_database(loc.database) as db:
        event(db, run, "run", "started")
        try:
            while not (stop and stop(0)):
                config = Config.load(loc.config)
                enabled = config.enabled(permissions)
                for name, child in list(children.items()):
                    if not child.is_alive():
                        code = child.exitcode
                        child.join()
                        child.close()
                        del children[name]
                        if code:
                            event(db, run, name, "busy" if code == 3 else "crashed", exit=code)
                            cooldown[name] = monotonic() + 10
                    elif not enabled[name]:
                        _stop([children.pop(name)])
                if config != previous or time() >= next_tick:
                    try:
                        result = tick(loc, config, permissions, run)
                    except (sqlite3.Error, OSError):
                        event(db, run, "tick", "retry")
                    else:
                        print(
                            json.dumps({"mode": "runtime-tick", **result}, ensure_ascii=False),
                            flush=True,
                        )
                    next_tick = time() + config.tick_seconds
                    previous = config
                for name, start in enabled.items():
                    if start and name not in children and monotonic() >= cooldown.get(name, 0):
                        process = context.Process(
                            target=_child, args=(name, loc, permissions, run), name=f"reels-{name}"
                        )
                        process.start()
                        children[name] = process
                if stop:
                    if stop(1000):
                        break
                else:
                    sleep(1)
        finally:
            _stop(list(children.values()))
            event(db, run, "run", "stopped")
