"""Шаги мастера. Все проверки выполняются без записи роликов и вызовов модели."""

import atexit
import os
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.codex.cli import Codex, parser_home
from reels.adapters.sqlite.database import open_database
from reels.adapters.telegram.api import Telegram, TelegramError, TemporaryError
from reels.application.judge import ExecutionError, Paused
from reels.application.media import ModelUnavailable
from reels.runtime.bot import Settings, _pair
from reels.runtime.config import Location
from reels.runtime.logins import _instagram
from reels.runtime.recovery import _offline
from reels.runtime.setup_config import check_database


def instagram(loc: Location, *, login: bool) -> None:
    try:
        with _offline(loc):
            if (loc.root / "chrome").is_symlink():
                raise ValueError("Для входа нужен отдельный профиль Chrome без ссылки.")
            status = _instagram(loc.root, chrome=True, login=login)
    except ImportError:
        raise ValueError("Установите зависимости мастера и перезапустите его.") from None
    except OSError:
        raise ValueError("Не удалось открыть отдельный профиль Google Chrome.") from None
    if status == "busy":
        raise ValueError("Профиль занят. Остановите сборщик и повторите проверку.")
    if status in ("no_profile", "login_required"):
        raise ValueError("Войдите в Instagram в отдельном окне Chrome, затем нажмите ⌘Q.")
    if status != "ok":
        raise ValueError("Не удалось открыть Reels. Проверьте соединение и вход в Instagram.")


def telegram(loc: Location, token: str, link: Callable[[str], None]) -> None:
    path = loc.root / "telegram.json"
    token = token.strip()
    try:
        with _offline(loc):
            check_database(loc)
            if path.exists() or path.is_symlink():
                if token:
                    raise ValueError("Чат уже привязан. Проверьте существующее подключение.")
                Telegram(loc.binding().token).identity()
                return
            if loc.trial is not None:
                raise ValueError("Привязка изменилась. Перезапустите мастер.")
            if not token:
                raise ValueError("Вставьте токен отдельного бота из BotFather.")
            api = Telegram(token)
            bot_id, name = api.identity()
            with open_database(loc.data / "reels.sqlite3") as db:
                owner = _pair(db, api, bot_id, name, link=link)
            Settings(token, owner, loc.trial).save(path, exclusive=True)
    except TemporaryError:
        raise ValueError("Telegram временно недоступен. Повторите проверку позже.") from None
    except TelegramError:
        raise ValueError("Проверьте токен BotFather и остановите другие запуски бота.") from None
    except FileExistsError:
        raise ValueError("Привязка изменилась. Перезапустите мастер.") from None
    except (OSError, sqlite3.Error):
        raise ValueError("Не удалось открыть базу или сохранить привязку Telegram.") from None


_PROFILE = b'cli_auth_credentials_store = "file"\nforced_login_method = "chatgpt"\n'


def codex_home(loc: Location) -> Path:
    return parser_home(loc.root)


def _run_private(command: list[str], timeout: int, *, profile: Path | None = None) -> bool:
    # Не передаём CLI ключи и способ авторизации из окружения запустившего его приложения.
    env = None
    if profile is not None:
        allowed = ("PATH", "TMPDIR", "LANG", "SSL_CERT_FILE", "CODEX_CA_CERTIFICATE")
        env = {key: os.environ[key] for key in allowed if key in os.environ}
        env.update(HOME=str(profile), CODEX_HOME=str(profile))
    with subprocess.Popen(
        command,
        cwd=profile,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        umask=0o077,
    ) as process:

        def stop() -> None:
            if process.poll() is not None:
                return
            # При установке через npm у процесса входа есть дочерний бинарник.
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

        # Терминал могут закрыть, пока поток мастера ждёт подтверждения в браузере.
        atexit.register(stop)
        try:
            return process.wait(timeout=timeout) == 0
        finally:
            stop()
            atexit.unregister(stop)


def _private(path: Path) -> None:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError("Проверьте права на файлы профиля Codex для Reels.")


def _check_config(config: Path) -> None:
    _private(config)
    if config.read_bytes() != _PROFILE:
        raise ValueError("Изменены настройки профиля Codex для Reels.")


def _verify(loc: Location, home: Path) -> None:
    _check_config(home / "config.toml")
    _private(home / "auth.json")
    Codex(loc.root, home=home).check_login()


def _mark_linked(loc: Location) -> None:
    marker = loc.root / "codex.linked"
    if marker.exists():
        _private(marker)
    else:
        marker.touch(mode=0o600, exist_ok=False)


def _login(loc: Location, cli: str, home: Path) -> None:
    # Работаем в соседнем временном каталоге. При отмене входа очищаются и логи CLI.
    target = home / "config.toml"
    if home.exists() and any(home.iterdir()):
        if not target.is_file():
            raise ValueError("Каталог Codex для Reels уже используется другим профилем.")
        _check_config(target)
    with TemporaryDirectory(dir=home.parent, prefix=".reels-login-") as work:
        stage = Path(work)
        config = stage / "config.toml"
        with config.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(_PROFILE)
        if not _run_private([cli, "login"], 300, profile=stage):
            raise Paused("login_required")
        _verify(loc, stage)

        home.mkdir(mode=0o700, exist_ok=True)
        if codex_home(loc) != home:
            raise ValueError("Каталог профиля Codex изменился.")
        if target.exists():
            _check_config(target)
        else:
            target.hardlink_to(config)
        auth = home / "auth.json"
        previous = stage / "previous"
        if auth.exists() or auth.is_symlink():
            _private(auth)
            previous.hardlink_to(auth)
        (stage / "auth.json").replace(auth)
        try:
            _verify(loc, home)
            _mark_linked(loc)
        except BaseException:
            if previous.exists():
                previous.replace(auth)
            else:
                auth.unlink(missing_ok=True)
            raise


def _speech(progress: Callable[[str], None]) -> None:
    from reels.adapters.media.speech import model_path

    progress("Проверяем локальную модель распознавания речи…")
    try:
        model_path()
        return
    except ModelUnavailable:
        progress("Загружаем модель распознавания речи, около 484 МБ…")
    if not _run_private([sys.executable, "-I", "-m", "reels", "media", "download"], 1800):
        raise ValueError("Не удалось загрузить модель речи. Проверьте подключение.")


def codex(loc: Location, *, login: bool, progress: Callable[[str], None]) -> None:
    with _offline(loc):
        cli = shutil.which("codex")
        if not cli:
            raise ValueError("Установите Codex CLI и откройте мастер заново или отключите оценку.")
        try:
            home = codex_home(loc)
            if login:
                progress("В браузере выберите аккаунт ChatGPT для Reels и завершите вход…")
                _login(loc, cli, home)
            else:
                progress("Проверяем привязку Codex для Reels…")
                _verify(loc, home)
                _mark_linked(loc)
        except (Paused, subprocess.TimeoutExpired, FileNotFoundError):
            raise ValueError(
                "Войдите в свой аккаунт ChatGPT для Reels и повторите проверку."
            ) from None
        except (ExecutionError, OSError):
            raise ValueError("Не удалось проверить вход. Проверьте установку Codex CLI.") from None
        try:
            _speech(progress)
        except (ImportError, OSError, subprocess.TimeoutExpired):
            raise ValueError("Проверьте установку зависимостей и доступ к модели речи.") from None
