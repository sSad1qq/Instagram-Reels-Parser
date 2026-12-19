"""Локальная копия одной базы и только зарегистрированных в ней материалов."""

import argparse
import errno
import json
import os
import shutil
import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.sqlite.collector import verify_captures
from reels.adapters.sqlite.database import read_database
from reels.adapters.sqlite.recovery import archive_info, confirm, restore_state, snapshot, status
from reels.private import is_link, make_private, private_mkdir
from reels.runtime.config import WORKERS, Location
from reels.runtime.locks import process_lock
from reels.runtime.paths import data_root, trial_directory

_SNAPSHOT = "snapshot.sqlite3"
_MANIFEST = "manifest.json"


def _directory(value: Path) -> Path:
    path = value.expanduser()
    if (
        not path.is_absolute()
        or is_link(path)
        or (os.name == "nt" and any(is_link(p) for p in path.parents))
    ):
        raise ValueError("Укажите абсолютный путь к каталогу без ссылки")
    path = path.resolve()
    if any((p / ".git").exists() for p in (path, *path.parents)):
        raise ValueError("Резервную копию и данные нужно хранить вне Git")
    return path


@contextmanager
def _new_directory(target: Path, *sources: Path) -> Iterator[Path]:
    path = _directory(target)
    if any(path.is_relative_to(p) or p.is_relative_to(path) for p in sources):
        raise ValueError("Нужен отдельный каталог вне исходных данных")
    if path.exists():
        raise FileExistsError
    # До проверки целиком работаем в закрытой папке на том же диске. При сбое
    # убираем только свой временный каталог, даже если цель успел создать другой запуск.
    with TemporaryDirectory(dir=path.parent, prefix=".reels-") as work:
        make_private(Path(work), directory=True)
        staging = Path(work) / "data"
        private_mkdir(staging)
        yield staging
        if path.exists() or is_link(path):
            raise FileExistsError
        try:
            staging.rename(path)
        except OSError as exc:
            if exc.errno == errno.ENOTEMPTY:
                raise FileExistsError from exc
            raise


def _digest(path: Path) -> str:
    if is_link(path) or not path.is_file():
        raise ValueError("Нужен обычный файл копии")
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def _copy(source: Path, dest: Path) -> None:
    with source.open("rb") as src, dest.open("xb") as out:
        make_private(dest, fd=out.fileno())
        shutil.copyfileobj(src, out, length=1024 * 1024)
        out.flush()
        os.fsync(out.fileno())


def _media(db: sqlite3.Connection, source: Path, target: Path) -> None:
    """Никаких путей из JSON. Файлы определяет реестр проверенной SQLite."""
    private_mkdir(target)

    def save(src: Path) -> None:
        group = target / src.parent.name
        private_mkdir(group, exist_ok=True)
        _copy(src, group / src.name)

    verify_captures(db, source, on_file=save)


@contextmanager
def _offline(loc: Location) -> Iterator[None]:
    # Обе команды очистки берут media.lock и collector.active. Отправитель,
    # бот и оценка имеют также ручные команды вне управляющего процесса.
    paths = [loc.data / f"runtime-{name}.lock" for name in ("run", *WORKERS)]
    paths.extend(loc.root / f"{name}.lock" for name in ("sender", "bot", "judge"))
    paths.extend((loc.data / "media.lock", loc.data / "collector.active"))
    with ExitStack() as stack:
        for path in paths:
            stack.enter_context(process_lock(path, ValueError("Сначала остановите процессы Reels")))
        yield


def backup(loc: Location, target: Path) -> dict[str, object]:
    source = loc.database
    with _offline(loc), _new_directory(target, loc.root) as dest:
        path = dest / _SNAPSHOT
        snapshot(source, path, loc.trial)
        make_private(path)
        with read_database(path) as db:
            _media(db, loc.data / "artifacts", dest / "artifacts")
            info = archive_info(db, dest / "artifacts")
        info["sha256"] = _digest(path)
        # Незаконченную копию без manifest.json восстановить нельзя.
        with (dest / _MANIFEST).open("x", encoding="utf-8") as out:
            make_private(dest / _MANIFEST, fd=out.fileno())
            json.dump(info, out, ensure_ascii=False, sort_keys=True, indent=2)
            out.flush()
            os.fsync(out.fileno())
        return info


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Повтор поля в манифесте")
    return fields


def verify(source: Path) -> dict[str, object]:
    source = _directory(source)
    path = source / _SNAPSHOT
    meta = source / _MANIFEST
    if is_link(meta) or not meta.is_file() or meta.stat().st_size > 1024 * 1024:
        raise ValueError("Нет корректного manifest.json")
    if any(p.name.startswith(_SNAPSHOT + "-") for p in source.iterdir()):
        raise ValueError("В копии обнаружен отдельный журнал SQLite")
    folder = source / "artifacts"
    if is_link(folder) or not folder.is_dir():
        raise ValueError("Повреждён каталог материалов")
    try:
        saved = json.loads(meta.read_bytes(), object_pairs_hook=_unique_pairs)
    except (ValueError, RecursionError):
        raise ValueError("Не удалось прочитать manifest.json") from None
    digest = _digest(path)
    if not isinstance(saved, dict) or saved.get("sha256") != digest:
        raise ValueError("Не совпала контрольная сумма SQLite")
    with read_database(path, allow_older=True) as db:
        if db.execute("PRAGMA user_version").fetchone()[0] < 12:
            raise ValueError("Для восстановления нужна резервная копия Reels")
        info = archive_info(db, folder)
    info["sha256"] = digest
    # В Python 1 == True и 0 == False. В манифесте числа и флаги не взаимозаменяемы.
    if json.dumps(info, sort_keys=True) != json.dumps(saved, sort_keys=True):
        raise ValueError("Содержимое копии отличается от manifest.json")
    return info


def restore(source: Path, target: Path, root: Path) -> dict[str, object]:
    source = _directory(source)
    info = verify(source)
    trial = info["trial"]
    if trial is not None and not isinstance(trial, str):
        raise ValueError("Некорректное имя теста")
    with _new_directory(target, root, source) as dest:
        data = trial_directory(dest, trial)
        path = data / "reels.sqlite3"
        _copy(source / _SNAPSHOT, path)
        if _digest(path) != info["sha256"]:
            raise ValueError("Копия SQLite изменилась во время восстановления")
        with read_database(path, allow_older=True) as db:
            _media(db, source / "artifacts", data / "artifacts")
        changes = restore_state(path)
        result = status(path, trial)
        for field in (
            "rows",
            "last_updates",
            "pauses",
            "slots",
            "remaining",
            "reserved_without_result",
            "captures",
            "files",
            "videos",
            "media_bytes",
        ):
            if result[field] != info[field]:
                raise ValueError(f"После восстановления изменилось поле {field}")
        return {"trial": trial, **result, **changes}


def recovery_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="проверить три сбоя на вымышленных данных без сети")
    save = actions.add_parser("backup", help="сохранить базу и связанные файлы")
    check = actions.add_parser("verify", help="проверить копию без восстановления")
    load = actions.add_parser("restore", help="восстановить в отдельный новый REELS_HOME")
    report = actions.add_parser(
        "status", allow_abbrev=False, help="сверить восстановленные данные без сети"
    )
    report.add_argument(
        "--review", action="store_true", help="показать получателей, номера сообщений и ссылки"
    )
    unlock = actions.add_parser(
        "confirm", allow_abbrev=False, help="снять блокировку после сверки с чатом"
    )
    unlock.add_argument("--id", required=True, help="restore_id из status")
    unlock.add_argument(
        "--history-checked", required=True, action="store_true", help="история сверена"
    )
    unlock.add_argument(
        "--pending", type=int, nargs="+", default=[], help="номера неотправленных pending"
    )
    for action in (save, report, unlock):
        action.add_argument("--trial", help="имя теста вместо рабочей базы")
    for action in (save, load):
        action.add_argument("--to", type=Path, required=True, help="новый каталог вне Git")
    for action in (check, load):
        action.add_argument("--from", type=Path, required=True, dest="source", help="каталог копии")


def _execute(args: argparse.Namespace) -> dict[str, object]:
    if args.action == "demo":
        from reels.runtime.pilot import demo

        return demo(recovery=True)
    if args.action == "verify":
        return verify(args.source)
    if args.action == "restore":
        return restore(args.source, args.to, data_root())
    loc = Location.current(args.trial)
    if args.action == "backup":
        return backup(loc, args.to)
    if args.action == "status":
        return status(loc.database, loc.trial, review=args.review)
    with _offline(loc):
        confirm(loc.database, loc.trial, args.id, args.pending)
    return {"blocked": False}


def recovery(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    try:
        result = _execute(args)
        print(json.dumps({"mode": "recovery-" + args.action, **result}, ensure_ascii=False))
        if result.get("ok") is False:
            parser.exit(1)
    except FileExistsError:
        parser.exit(1, "Каталог уже существует. Выберите новый путь.\n")
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Ошибка восстановления — {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Операция остановлена. Проверьте копию перед использованием.\n")
