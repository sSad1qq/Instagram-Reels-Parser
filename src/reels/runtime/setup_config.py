"""Настройка расписания для одной локальной привязки Reels."""

import json
import os
import tomllib
from dataclasses import replace
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from reels.adapters.sqlite.database import open_database, read_database, require_active
from reels.private import is_link, is_private, make_private
from reels.runtime.bot import Settings
from reels.runtime.config import Config, Location
from reels.runtime.locks import process_lock
from reels.runtime.paths import data_root, trial_directory
from reels.runtime.recovery import _offline

_FIELDS = {
    "timezone",
    "collect_at",
    "session_size",
    "judging_enabled",
    "daily_calls",
    "digest_at",
    "delivery_enabled",
}
_ENABLED = ("collection_enabled", "media_enabled", "bot_enabled", "chrome")


def _trial(root: Path) -> str | None:
    binding = root / "telegram.json"
    if is_link(binding):
        raise ValueError("Для telegram.json нужен обычный файл без ссылки")
    return Settings.load(binding).trial if binding.exists() else None


def wizard_location() -> Location:
    root = data_root()
    trial = _trial(root)
    trial_directory(root, trial, create=False)
    return Location(root, trial)


def check_database(loc: Location) -> None:
    """Существующую базу мастер не обновляет и не снимает блокировку восстановления."""
    if _trial(loc.root) != loc.trial:
        raise ValueError("Привязка Telegram изменилась. Откройте мастер заново")
    database = loc.data / "reels.sqlite3"
    if is_link(database) or database.exists():
        with read_database(database) as db:
            require_active(db)
    elif (loc.root / "telegram.json").exists():
        raise ValueError("Не найдена база привязанного бота. Проверьте каталог данных")


def load_config(loc: Location) -> Config:
    path = loc.config
    if is_link(path):
        raise ValueError("Для runtime.toml нужен обычный файл без ссылки")
    if path.exists():
        return Config.load(path)
    return Config(
        collect_at=("10:00", "16:30"),
        collection_enabled=True,
        media_enabled=True,
        bot_enabled=True,
        manual_review=True,
    )


def _updated(previous: Config, values: dict[str, object]) -> Config:
    if not isinstance(values, dict) or values.keys() != _FIELDS:
        raise ValueError("Проверьте набор полей расписания")

    def get[T](key: str, kind: type[T]) -> T:
        value = values[key]
        if type(value) is not kind:
            raise ValueError(f"Неверный тип параметра {key}")
        return value

    times = values["collect_at"]
    if not isinstance(times, list) or not 1 <= len(times) <= 12:
        raise ValueError("Выберите от 1 до 12 сеансов сбора")
    judging = get("judging_enabled", bool)
    config = replace(
        previous,
        timezone=get("timezone", str),
        collect_at=tuple(times),
        session_size=get("session_size", int),
        judging_enabled=judging,
        daily_calls=get("daily_calls", int),
        digest_at=get("digest_at", str),
        delivery_enabled=get("delivery_enabled", bool),
        collection_enabled=True,
        media_enabled=True,
        bot_enabled=True,
        chrome=True,
        manual_review=not judging,
    )
    config.validate()
    if judging and not config.daily_calls:
        raise ValueError("Задайте положительный лимит вызовов Codex в день")
    if not judging and (config.daily_calls or config.digest_at):
        raise ValueError("Без оценки Codex оставьте нулевой лимит и пустое время подборки")
    if config.delivery_enabled and not (judging and config.digest_at):
        raise ValueError("Для отправки включите оценку Codex и задайте время подборки")
    return config


def _render(source: bytes, config: Config) -> bytes:
    # Файл плоский. Разбираем присваивания целиком, в том числе многострочные списки.
    keys = _FIELDS.union(_ENABLED, ("manual_review",))
    result: list[str] = []
    block = ""
    for line in source.decode("utf-8").splitlines(keepends=True):
        block += line
        try:
            entry = tomllib.loads(block)
        except tomllib.TOMLDecodeError:
            continue
        key = next(iter(entry), "")
        if key in keys:
            keys.remove(key)
            value = getattr(config, key)
            if entry[key] != (list(value) if isinstance(value, tuple) else value):
                # Значения мастера не содержат '#'. Сохраняем комментарии и отступы.
                first, *rest = block.splitlines(keepends=True)
                name, _, rhs = first.partition("=")
                old = rhs.partition("#")[0].strip()
                block = name + "=" + rhs.replace(old, json.dumps(value), 1)
                block += "".join(s[s.index("#") :] for s in rest if "#" in s)
        result.append(block)
        block = ""
    if block:
        raise ValueError("Проверьте синтаксис runtime.toml")
    text = "".join(result)
    if keys and text and not text.endswith("\n"):
        text += "\n"
    for key in sorted(keys):
        text += f"{key} = {json.dumps(getattr(config, key))}\n"
    return text.encode("utf-8")


def _write(path: Path, data: bytes) -> None:
    with path.open("xb") as out:
        make_private(path, fd=out.fileno())
        out.write(data)
        out.flush()
        os.fsync(out.fileno())


def save_config(loc: Location, previous: Config, values: dict[str, object]) -> Config:
    config = _updated(previous, values)
    path = loc.config
    changed = "Настройки изменились. Откройте мастер заново"
    with _offline(loc), process_lock(loc.root / "collector.lock"):
        database = loc.data / "reels.sqlite3"
        fresh = not database.exists()
        check_database(loc)
        if load_config(loc) != previous:
            raise ValueError(changed)
        before = path.read_bytes() if path.exists() else None
        template = files("reels.runtime").joinpath("runtime.toml")
        after = _render(template.read_bytes() if before is None else before, config)
        with TemporaryDirectory(dir=loc.data, prefix=".setup-") as work:
            make_private(Path(work), directory=True)
            temp = Path(work) / path.name
            _write(temp, after)
            if Config.load(temp) != config:
                raise ValueError("Не удалось сохранить параметры runtime.toml")
            if fresh:
                # Не открывать для миграции файл, появившийся после проверки.
                new_database = Path(work) / database.name
                with open_database(new_database):
                    pass
                database.hardlink_to(new_database)
            if before is None:
                try:
                    path.hardlink_to(temp)
                except FileExistsError:
                    raise ValueError(changed) from None
            elif after != before or not is_private(path):
                backup = Path(work) / f"runtime.toml.{uuid4().hex}.bak"
                _write(backup, before)
                if Config.load(backup) != previous or is_link(path) or path.read_bytes() != before:
                    raise ValueError(changed)
                backup.replace(loc.data / backup.name)
                temp.replace(path)
    return config
