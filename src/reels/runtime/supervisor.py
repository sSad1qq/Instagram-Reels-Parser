"""Запуск в терминале на Mac. Каждый дочерний процесс открывает собственную БД."""

import json
import signal
import sqlite3
import sys
from contextlib import ExitStack
from multiprocessing import get_context, parent_process
from multiprocessing.process import BaseProcess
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


def _interrupt(signum: int, frame: FrameType | None) -> None:
    raise KeyboardInterrupt


def _parent_running() -> bool:
    parent = parent_process()
    return parent is None or parent.is_alive()


def _wait(seconds: int) -> None:
    until = monotonic() + seconds
    while _parent_running() and (remaining := until - monotonic()) > 0:
        sleep(min(remaining, 1))


def worker_loop(
    name: str, loc: Location, permissions: Permissions, run: str, *, once: bool = False
) -> str:
    worker = Worker(
        name, loc, run, adapt_feed=permissions.adapt_feed, auto_dialogues=permissions.auto_dialogues
    )
    with ExitStack() as stack:
        stack.enter_context(process_lock(loc.data / f"runtime-{name}.lock", Busy()))
        # Опрос и отправка несовместимы со сменой привязки и вторым таким же процессом.
        if name in ("bot", "sender"):
            stack.enter_context(process_lock(loc.root / f"{name}.lock", Busy()))
        db = stack.enter_context(open_database(loc.database))
        if name == "collector" and permissions.adapt_feed:
            stack.enter_context(process_lock(loc.data / "adaptive-feed.lock", Busy()))
            event(db, run, name, "started", adapt_feed=1)
        elif name == "sender" and permissions.auto_dialogues:
            stack.enter_context(process_lock(loc.data / "auto-dialogues.lock", Busy()))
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
    run = uuid4().hex
    context = get_context("spawn")
    children: dict[str, BaseProcess] = {}
    cooldown: dict[str, float] = {}
    previous: Config | None = None
    next_tick = 0.0
    with process_lock(loc.data / "runtime-run.lock"), open_database(loc.database) as db:
        event(db, run, "run", "started")
        try:
            while True:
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
                sleep(1)
        finally:
            _stop(list(children.values()))
            event(db, run, "run", "stopped")
