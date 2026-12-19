"""Личный локальный мастер. Браузер передаёт только параметры показанных действий."""

import json
import os
import secrets
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import webbrowser
from contextlib import redirect_stdout
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from importlib.util import find_spec
from socketserver import TCPServer
from typing import cast
from zoneinfo import available_timezones

from reels.adapters.sqlite.database import read_connection
from reels.runtime import setup_accounts as accounts
from reels.runtime import setup_install
from reels.runtime.config import Config, Location, Permissions
from reels.runtime.locks import lock_active, process_lock
from reels.runtime.scheduler import activity
from reels.runtime.setup_config import check_database, load_config, save_config, wizard_location
from reels.runtime.supervisor import WINDOWS_JOB, WindowsJob, _interrupt

_ASSETS = {
    "/": ("index.html", "text/html"),
    "/setup.css": ("setup.css", "text/css"),
    "/setup.js": ("setup.js", "text/javascript"),
}
_TASKS = {
    "instagram": "Проверяем ленту в Chrome…",
    "telegram": "Проверяем бота…",
    "codex": "Проверяем вход в Codex…",
    "save": "Сохраняем расписание…",
    "start": "Запускаем процессы…",
    "stop": "Останавливаем процессы…",
}
_ZONES = sorted(available_timezones() | {"UTC"})


def _other_process(loc: Location) -> bool:
    return any(activity(loc.data).values()) or any(
        lock_active(loc.root / f"{name}.lock") for name in ("bot", "sender", "collector", "judge")
    )


def _summary(loc: Location) -> dict[str, object]:
    """Только счётчики и состояния. Не передаём в браузер журнал, пути и личные данные."""
    with read_connection(loc.database) as db:
        shows = db.execute("SELECT COUNT(*) FROM shows WHERE reel_code IS NOT NULL").fetchone()[0]
        waiting = db.execute(
            "SELECT count(*) FROM current_feedback WHERE recipient_id = ? "
            "AND (rating IS NULL OR rating='unsure')",
            (loc.binding().owner,),
        ).fetchone()[0]
        recent = dict(
            db.execute(
                "SELECT component, event FROM runtime_events WHERE id IN "
                "(SELECT max(id) FROM runtime_events GROUP BY component)"
            )
        )
    return {"shows": shows, "waiting": waiting, "active": activity(loc.data), "events": recent}


def _launch(
    loc: Location, config: Config, job: WindowsJob | None = None
) -> subprocess.Popen[bytes]:
    args = [sys.executable, "-I", "-m", "reels", "runtime", "run", "--collect", "--poll"]
    if loc.trial:
        args.extend(["--trial", loc.trial])
    if config.judging_enabled:
        args.append("--use-codex")
    if config.delivery_enabled:
        args.append("--send")
    if job is not None:
        return subprocess.Popen(
            [sys.executable, "-X", "utf8", *args[1:]],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            env={**os.environ, WINDOWS_JOB: job.name},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    return subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL)


class Wizard:
    def __init__(self, loc: Location):
        self.loc = loc
        self.mac_app = sys.platform == "darwin" and os.getenv("REELS_MAC_APP") == "1"
        self._app_output = sys.stdout if self.mac_app else None
        self._app_running = False
        self.config = load_config(loc)
        self.binding = loc.binding() if (loc.root / "telegram.json").exists() else None
        self.lock = threading.RLock()
        self.process: subprocess.Popen[bytes] | None = None
        self.job: WindowsJob | None = None
        self.closed = False
        self.task = self.message = self.error = self.link = ""
        self.checked: set[str] = set()
        self.last = time.monotonic()
        self.saved = self._configured()

    def _configured(self) -> bool:
        c = self.config
        return bool(
            self.loc.config.exists()
            and self.binding
            and c.chrome
            and c.collection_enabled
            and c.media_enabled
            and c.bot_enabled
            and c.collect_at
            and (c.manual_review or (c.judging_enabled and c.daily_calls and self.linked))
        )

    @property
    def linked(self) -> bool:
        return (self.loc.root / "codex.linked").is_file()

    def state(self) -> dict[str, object]:
        with self.lock:
            self.last = time.monotonic()
            if self.process and self.process.poll() is not None and not self.task:
                try:
                    self.stop()
                except ValueError as exc:
                    self.error = str(exc)
                else:
                    self.error = "Планировщик остановился. Проверьте настройки и запустите снова."
            busy = not (self.task or self.process) and _other_process(self.loc)
            report = None
            if self.process and not self.task:
                try:
                    report = _summary(self.loc)
                except (ValueError, sqlite3.Error, OSError):
                    pass
            return dict(
                task=self.task,
                message=self.message,
                error=self.error,
                link=self.link,
                checked=sorted(self.checked),
                config=asdict(self.config),
                saved=self.saved,
                bound=self.binding is not None,
                linked=self.linked,
                chrome=(self.loc.root / "chrome").is_dir(),
                existing=self.loc.config.exists(),
                busy=busy,
                running=self.process is not None,
                report=report,
                speech=find_spec("faster_whisper") is not None,
                cli=setup_install.codex_available(),
            )

    def _progress(self, message: str) -> None:
        with self.lock:
            self.message = message

    def _pair(self, url: str) -> None:
        with self.lock:
            self.link = url
            self.message = "Нажмите «Запустить» в личном чате бота. Ссылка действует 5 минут."

    def submit(self, name: str, data: dict[str, object]) -> None:
        with self.lock:
            if self.closed or self.task or self.process and name != "stop":
                raise ValueError("Дождитесь завершения текущего действия.")
            if name != "stop" and _other_process(self.loc):
                raise ValueError("Сначала остановите другие процессы Reels.")
            self.error = self.link = ""
            self.task = name
            self.message = _TASKS[name]
            self.checked.discard(name)
            threading.Thread(target=self._work, args=(name, data), daemon=True).start()

    def _work(self, name: str, data: dict[str, object]) -> None:
        error = ""
        try:
            self._perform(name, data)
        except ValueError as exc:
            error = str(exc)
        except Exception:
            # Ответы стороннего CLI и Telegram могут содержать секреты.
            error = "Не удалось выполнить действие. Проверьте подключение и повторите попытку."
        finally:
            with self.lock:
                if not error and name in ("telegram", "instagram", "codex"):
                    self.checked.add(name)
                self.error = error
                self.link = self.message = self.task = ""

    def _perform(self, name: str, data: dict[str, object]) -> None:
        loc = self.loc
        if name == "stop":
            self.stop()
            return
        if name == "instagram":
            login = data.get("login") is True
            if login:
                close = (
                    "закройте отдельное окно Chrome"
                    if sys.platform == "win32"
                    else "завершите отдельный Chrome через ⌘Q"
                )
                self._progress(f"Войдите в Instagram. Когда увидите ленту, {close}.")
            accounts.instagram(loc, login=login)
        elif name == "telegram":
            token = data.get("token", "")
            if not isinstance(token, str):
                raise ValueError("Проверьте токен бота.")
            accounts.telegram(loc, token.strip(), self._pair)
            self.binding = loc.binding()
        elif name == "codex":
            if find_spec("faster_whisper") is None:
                raise ValueError("Для автоматической оценки нужна сборка с распознаванием речи.")
            if not setup_install.codex_available() and data.get("install") is True:
                self._progress("Загружаем Codex CLI и сверяем контрольную сумму…")
                setup_install.install_codex()
                setup_install.add_codex_to_path()
            accounts.codex(loc, login=data.get("login") is True, progress=self._progress)
        elif name == "save":
            if not {"instagram", "telegram"} <= self.checked:
                raise ValueError("Подтвердите вход в Instagram и привязку Telegram.")
            if data.get("judging_enabled") and ("codex" not in self.checked or not self.linked):
                raise ValueError("Сначала войдите в свой аккаунт Codex.")
            if not self.binding or loc.binding() != self.binding:
                raise ValueError("Чат изменился. Откройте мастер заново.")
            self.config = save_config(loc, self.config, data)
            self.saved = True
        elif name == "start":
            self._start(data)

    def _start(self, data: dict[str, object]) -> None:
        c = self.config
        if (
            not self.saved
            or Config.load(self.loc.config) != c
            or self.loc.binding() != self.binding
        ):
            raise ValueError("Настройки изменились. Откройте мастер заново.")
        if data.get("collect") is not True or data.get("poll") is not True:
            raise ValueError("Подтвердите сбор и запуск бота.")
        if c.delivery_enabled and data.get("send") is not True:
            raise ValueError("Подтвердите отправку готовой очереди в Telegram.")
        if c.judging_enabled:
            if data.get("use_codex") is not True or not self.linked:
                raise ValueError("Подтвердите использование личного профиля Codex.")
            accounts.codex(self.loc, login=False, progress=self._progress)
        check_database(self.loc)
        if _other_process(self.loc):
            raise ValueError("Другой экземпляр Reels уже запущен.")
        self._progress("Проверяем запуск планировщика и бота…")
        if Config.load(self.loc.config) != c or self.loc.binding() != self.binding:
            raise ValueError("Настройки изменились. Откройте мастер заново.")
        try:
            with self.lock:
                if self.closed:
                    raise ValueError("Мастер уже закрыт.")
                self.job = WindowsJob() if sys.platform == "win32" else None
                self.process = process = _launch(self.loc, c, self.job)
            expected = c.enabled(Permissions(collect=True, poll=True, use_codex=True, send=True))
            for _ in range(160):
                if process.poll() is not None:
                    break
                active = activity(self.loc.data)
                if active["run"] and all(active[n] for n, on in expected.items() if on):
                    with self.lock:
                        if self.process is process:
                            self._stage(True)
                    return
                time.sleep(0.1)
            raise ValueError(
                "Не все процессы запустились. Проверьте, что другие копии Reels закрыты."
            )
        except Exception:
            self.stop()
            raise

    def _stage(self, running: bool) -> None:
        if not self.mac_app:
            if running:
                print("Reels запущен. Для остановки нажмите Ctrl+C.", flush=True)
            return
        if self._app_running == running:
            return
        self._app_running = running
        try:
            stage = "running" if running else "stopped"
            print(f"REELS_STAGE {stage}", file=self._app_output, flush=True)
        except BrokenPipeError:
            # Приложение уже завершилось. Дочерние процессы всё равно нужно остановить.
            pass

    def stop(self) -> None:
        with self.lock:
            process, job = self.process, self.job
            try:
                if process and process.poll() is None:
                    if job:
                        job.request_stop()
                    else:
                        process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            raise ValueError("Не удалось дождаться остановки Reels.") from None
                self._stage(False)
            finally:
                self.process = self.job = None
                if job:
                    job.close(
                        lambda: (
                            _other_process(self.loc)
                            or lock_active(self.loc.data / "media.lock")
                            or lock_active(self.loc.data / "collector.active")
                        )
                    )

    def close(self) -> None:
        with self.lock:
            self.closed = True
            self.stop()


class LocalServer(ThreadingHTTPServer):
    def server_bind(self) -> None:
        # У loopback уже известен адрес. Обратный DNS может задержать открытие на Mac.
        TCPServer.server_bind(self)
        self.server_name = "127.0.0.1"
        self.server_port = self.server_address[1]

    def __init__(self, wizard: Wizard):
        super().__init__(("127.0.0.1", 0), Handler)
        self.wizard = wizard
        self.key = secrets.token_urlsafe(32)
        self.origin = f"http://127.0.0.1:{self.server_port}"
        self.url = self.origin + "/#" + self.key
        self.timeout = 1

    def handle_error(self, request: object, client_address: object) -> None:
        # Не журналируем тело запроса или строку обращения.
        pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    @property
    def app(self) -> LocalServer:
        return cast(LocalServer, self.server)

    def _reply(self, status: int, body: bytes = b"", kind: str = "application/json") -> None:
        self.send_response(status)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
            "object-src 'none'; form-action 'none'; connect-src 'self'",
        )
        self.end_headers()
        self.wfile.write(body)

    def _local(self) -> bool:
        return self.headers.get("Host") == f"127.0.0.1:{self.app.server_port}"

    def do_GET(self) -> None:
        if not self._local() or self.path not in _ASSETS:
            self._reply(404)
            return
        name, kind = _ASSETS[self.path]
        self._reply(200, files("reels.runtime").joinpath("setup_ui", name).read_bytes(), kind)

    def do_POST(self) -> None:
        key = self.headers.get("X-Reels-Setup", "")
        if (
            not self._local()
            or self.headers.get("Origin") != self.app.origin
            or not key.isascii()
            or not secrets.compare_digest(key, self.app.key)
            or self.headers.get("Content-Type") != "application/json"
        ):
            self._reply(403)
            return
        action = self.path.removeprefix("/api/")
        if not self.path.startswith("/api/") or action not in (*_TASKS, "state", "init"):
            self._reply(404)
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if not 1 <= length <= 4096:
                raise ValueError
            self.connection.settimeout(4)
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError
        except (ValueError, OSError, RecursionError):
            self._reply(400)
            return
        wizard = self.app.wizard
        if action in _TASKS:
            try:
                wizard.submit(action, data)
            except ValueError as exc:
                self._reply(409, json.dumps({"error": str(exc)}).encode())
                return
        result = wizard.state()
        if action == "init":
            result["zones"] = _ZONES
            result["platform"] = "windows" if sys.platform == "win32" else "mac"
            result["mac_app"] = wizard.mac_app
        self._reply(200, json.dumps(result).encode())


def _open_wizard(url: str) -> None:
    try:
        if sys.platform == "win32":
            os.startfile(url)
        else:
            webbrowser.open(url)
    except (OSError, webbrowser.Error):
        print("Откройте ссылку выше в браузере на этом компьютере.", flush=True)


def serve() -> None:
    loc = wizard_location()
    setup_install.add_codex_to_path()
    signal.signal(signal.SIGTERM, _interrupt)
    for name in ("SIGHUP", "SIGBREAK"):
        if (number := getattr(signal, name, None)) is not None:
            signal.signal(number, _interrupt)
    with process_lock(loc.root / "setup.lock", ValueError("Мастер уже открыт на этом компьютере")):
        wizard = Wizard(loc)
        with LocalServer(wizard) as server:
            try:
                if wizard.mac_app:
                    parent = os.getenv("REELS_MAC_PARENT_PID")
                    print("REELS_READY " + server.url, flush=True)
                    # Оставляем в канале приложения только адрес и смену состояния.
                    with open(os.devnull, "w") as quiet, redirect_stdout(quiet):
                        while not parent or str(os.getppid()) == parent:
                            server.handle_request()
                    return
                print("Мастер Reels открыт. Оставьте это окно открытым.", flush=True)
                print("Чтобы вернуться в мастер, откройте личную ссылку. Не пересылайте её.")
                print(server.url, flush=True)
                _open_wizard(server.url)
                while wizard.process or wizard.task or time.monotonic() - wizard.last < 1800:
                    server.handle_request()
            finally:
                wizard.close()
