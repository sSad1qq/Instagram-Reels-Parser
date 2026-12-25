"""Проверка входа и оценка на Mac и Windows без API-ключей в окружении."""

import hashlib
import json
import os
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.codex.contract import (
    ENGLISH_INSTRUCTIONS,
    INNUENDO_INSTRUCTIONS,
    INNUENDO_SCHEMA,
    INSTRUCTIONS,
    INTERACTION_INSTRUCTIONS,
    INTERACTION_SCHEMA,
    SCHEMA,
)
from reels.application.judge import Candidate, ExecutionError, Paused
from reels.private import is_link, is_private, make_private

WINDOWS_VERSION = "0.177.4"
WINDOWS_BINARY_SHA256 = "a7e945068d6eee4c2f6ffbaf0e7532fb1f2fbee787f87c967c0303d81a19b03b"


def windows_binary() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    if not base.is_absolute():
        raise ValueError("Для кэша Codex нужен абсолютный путь.")
    return base / "instagram-reels-parser-cache" / f"codex-{WINDOWS_VERSION}" / "codex.exe"


def executable() -> str | None:
    if sys.platform != "win32":
        return shutil.which("codex")
    # Не запускаем оболочки .cmd и программы из текущего каталога Windows.
    binary = windows_binary()
    try:
        if (
            is_link(binary.parent.parent)
            or not is_private(binary.parent, directory=True)
            or is_link(binary)
            or not binary.is_file()
        ):
            return None
        with binary.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() == WINDOWS_BINARY_SHA256:
                return str(binary)
    except OSError:
        return None
    return None


def windows_env(work: Path, profile: Path) -> dict[str, str]:
    """CLI видит отдельный профиль. Не наследуем ключи, настройки прокси и пути Reels."""
    system = Path(os.environ["SystemRoot"])
    return {
        "SystemRoot": str(system),
        "WINDIR": str(system),
        "PATH": str(system / "System32"),
        "TEMP": str(work),
        "TMP": str(work),
        "HOME": str(work),
        "USERPROFILE": str(work),
        "LOCALAPPDATA": str(work),
        "APPDATA": str(work),
        "CODEX_HOME": str(profile),
    }


# read-only самого CLI ограничивает запись команд, но не чтение данных приложения.
# Системное ограничение наследуют также дочерние процессы. Пути передаём параметрами.
_PROFILE = """
(version 1)
(allow default)
(deny file-read-data file-write* (subpath (param "USER"))
      (subpath "/private/tmp") (subpath "/private/var/folders"))
(allow file-read-data (subpath (param "CLI")) (literal (param "NODE"))
      (subpath (string-append (param "CODEX") "/rules"))
      (literal (string-append (param "CODEX") "/auth.json")))
(allow file-read-data file-write* (subpath (param "WORK"))
      (literal (string-append (param "CODEX") "/installation_id")))
(deny file-read* file-write* (subpath (param "DATA")))
"""
_LOGIN = '(allow file-read-data (literal (string-append (param "CODEX") "/config.toml")))'
_DISABLED = (
    "shell_tool",
    "shell_snapshot",
    "view_image",
    "apps",
    "plugins",
    "hooks",
    "computer_use",
    "multi_agent",
    "memories",
    "image_generation",
)


def parser_home(root: Path) -> Path:
    """Соседний профиль доступен CLI, а каталог с данными парсера закрыт sandbox."""
    root = root.resolve()
    path = root.with_name(root.name + "-codex")
    default = Path.home() / ".codex"
    global_home = Path(os.environ.get("CODEX_HOME", default)).expanduser().resolve()
    if is_link(path) or path in (global_home, default.resolve()):
        raise ValueError("Для входа нужен отдельный каталог Codex без символической ссылки")
    if path.exists():
        if not is_private(path, directory=True):
            raise ValueError("Доступ к профилю Codex должен быть только у владельца")
        for name in ("config.toml", "auth.json"):
            if is_link(path / name):
                raise ValueError("Файлы профиля Codex не должны быть ссылками")
    return path


def _command(
    root: Path, work: Path, login: bool, profile: Path | None = None
) -> tuple[list[str], dict[str, str]]:
    if sys.platform == "win32":
        if not profile:
            raise ValueError("Сначала подключите личный профиль Codex в мастере Reels.")
        if work.is_relative_to(root) or profile.resolve().is_relative_to(root):
            raise ValueError("Хранилище Reels должно быть отдельно от Codex и временных файлов")
        binary = executable()
        if not binary or Path(binary).resolve().is_relative_to(root):
            raise ValueError("Не найден проверенный Codex CLI. Повторите установку в мастере.")
        return [binary], windows_env(work, profile)
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        raise ValueError("Для оценки нужен Mac с sandbox-exec или Windows x64")
    binary = executable()
    if not binary:
        raise ValueError("Не найден Codex CLI")
    cli = Path(binary).resolve()
    # npm ставит обёртку в @openai/codex/bin и платформенный пакет рядом с ней.
    package = cli.parent.parent if cli.name == "codex.js" else cli
    node = Path(shutil.which("node") or "/usr/bin/false").resolve()
    home = Path.home().resolve()
    codex = (profile or Path(os.environ.get("CODEX_HOME", home / ".codex"))).resolve()
    if work.is_relative_to(root) or codex.is_relative_to(root):
        raise ValueError("Хранилище Reels должно быть отдельно от Codex и временных файлов")
    args = [
        "/usr/bin/sandbox-exec",
        "-D",
        f"USER={home}",
        "-D",
        f"WORK={work}",
        "-D",
        f"DATA={root}",
        "-D",
        f"CLI={package}",
        "-D",
        f"NODE={node}",
        "-D",
        f"CODEX={codex}",
        "-p",
        _PROFILE + (_LOGIN if login else ""),
        binary,
    ]
    env = {
        "HOME": str(work),
        "TMPDIR": str(work),
        "CODEX_HOME": str(codex),
        "PATH": f"{node.parent}:/usr/bin:/bin",
        "LANG": "en_US.UTF-8",
    }
    return args, env


def _run(
    root: Path,
    work: Path,
    options: list[str],
    prompt: bytes = b"",
    *,
    login: bool = False,
    home: Path | None = None,
) -> tuple[int, bytes, bytes]:
    command, env = _command(root, work, login, home)
    if home is not None:
        command.extend(["-c", 'cli_auth_credentials_store="file"'])
    if sys.platform == "win32":
        from reels.adapters.codex.windows import run

        return run(root, work, command + options, env, prompt, login=login)
    try:
        with subprocess.Popen(
            command + options,
            cwd=work,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            try:
                out, err = process.communicate(prompt, timeout=15 if login else 120)
            except BaseException:
                # Обёртка npm запускает отдельный бинарник, останавливаем всю группу.
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                process.wait()
                raise
            return process.returncode, out, err
    except (OSError, subprocess.TimeoutExpired):
        raise ExecutionError from None


def _failure(events: bytes, stderr: bytes) -> None:
    # Не ищем «лимит» в ответе модели, подписи или сообщениях о ходе работы.
    errors = []
    for line in events.splitlines():
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict) and event.get("type") in ("error", "turn.failed"):
            errors.append(line)
    errors.extend(line for line in stderr.splitlines() if line.lower().startswith(b"error"))
    diagnostic = b" ".join(errors).lower()
    if any(
        key in diagnostic
        for key in (
            b"usage_limit_reached",
            b"usage limit",
            b"quota_exceeded",
            b"insufficient_quota",
            b"quota exceeded",
            b"rate_limit_exceeded",
            b"rate limit",
            b"429 too many requests",
        )
    ):
        raise Paused("quota_exhausted")
    if any(
        key in diagnostic
        for key in (
            b"401 unauthorized",
            b"not logged in",
            b"login required",
            b"please sign in",
            b"please log in",
            b"run codex login",
            b"session has expired",
            b"token has expired",
            b"token_expired",
            b"refresh_token",
            b"invalid_token",
            b"authentication failed",
        )
    ):
        raise Paused("login_required")
    raise ExecutionError


class Codex:
    def __init__(self, root: Path, *, home: Path | None = None):
        self.root = root.resolve()
        # Истечение входа в парсер не должно переключить его на чужую сессию.
        if home is None and (self.root / "codex.linked").exists():
            home = parser_home(self.root)
        self.home = home

    def check_login(self) -> None:
        with TemporaryDirectory() as temp:
            make_private(Path(temp), directory=True)
            code, out, err = _run(
                self.root, Path(temp).resolve(), ["login", "status"], login=True, home=self.home
            )
        if code or b"Logged in using ChatGPT" not in (out + b"\n" + err).splitlines():
            raise Paused("login_required")

    def evaluate(self, candidate: Candidate, images: tuple[bytes, ...], model: str) -> bytes:
        with TemporaryDirectory() as temp:
            work = Path(temp).resolve()
            if work.is_relative_to(self.root) or any((p / ".git").exists() for p in work.parents):
                raise ValueError("Для временных файлов Codex нужен отдельный каталог вне Git")
            make_private(work, directory=True)
            schema, instructions = SCHEMA, INSTRUCTIONS
            if candidate.require_innuendo:
                schema = INNUENDO_SCHEMA
                instructions += INNUENDO_INSTRUCTIONS
            elif candidate.guide is not None:
                schema = INTERACTION_SCHEMA
                instructions += INTERACTION_INSTRUCTIONS
                if candidate.english_only:
                    instructions += ENGLISH_INSTRUCTIONS
            (work / "schema.json").write_text(json.dumps(schema), encoding="utf-8")
            args = [
                "exec",
                "--model",
                model,
                "--sandbox",
                "read-only",
                "--ephemeral",
                "--skip-git-repo-check",
                "--ignore-user-config",
                "--json",
                "--output-schema",
                "schema.json",
                "--output-last-message",
                "result.json",
                "-c",
                'forced_login_method="chatgpt"',
                "-c",
                'web_search="disabled"',
                "-c",
                "project_doc_max_bytes=0",
                "-c",
                'history.persistence="none"',
                "-c",
                f"log_dir={json.dumps(str(work))}",
                "-c",
                f"sqlite_home={json.dumps(str(work))}",
                "--enable",
                "skip_host_skill_discovery",
            ]
            for feature in _DISABLED:
                args.extend(["--disable", feature])
            if sys.platform == "win32":
                args.extend(["--ignore-rules", "-c", 'approval_policy="never"'])
                for feature in (
                    "unified_exec",
                    "code_mode",
                    "code_mode_host",
                    "browser_use",
                    "browser_use_external",
                    "multi_agent_v2",
                    "request_permissions_tool",
                    "config_tools",
                    "remote_plugin",
                ):
                    args.extend(["--disable", feature])
            for frame, data in zip(candidate.frames, images, strict=True):
                name = f"{frame.number}.jpg"
                (work / name).write_bytes(data)
                args.extend(["--image", name])
            prompt = (instructions + "\n" + candidate.payload()).encode()
            code, out, err = _run(self.root, work, [*args, "-"], prompt, home=self.home)
            if code:
                _failure(out, err)
            path = work / "result.json"
            if is_link(path) or not path.is_file() or path.stat().st_size > 32768:
                raise ExecutionError
            return path.read_bytes()
