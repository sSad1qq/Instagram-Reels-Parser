"""Настройки запуска. Разрешения процесса не расширяются при перечитывании файла."""

import re
import tomllib
from dataclasses import dataclass, fields
from importlib.resources import files
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from reels.adapters.sqlite.database import open_database
from reels.application.collector import CLIP_SECONDS, MAX_MEDIA_BYTES, QUEUE_LIMIT
from reels.application.judge import MODEL, check_model
from reels.application.probe import TARGET
from reels.domain.digest import DEFAULT_LIMIT
from reels.private import is_link, is_private, make_private
from reels.runtime.bot import Settings
from reels.runtime.paths import data_root, trial_directory

WORKERS = ("collector", "media", "judge", "bot", "sender")


@dataclass(frozen=True)
class Permissions:
    collect: bool = False
    use_codex: bool = False
    poll: bool = False
    send: bool = False
    apply_cleanup: bool = False
    adapt_feed: bool = False
    auto_dialogues: bool = False
    apply_interests: bool = False
    reject_mismatches: bool = False


@dataclass(frozen=True)
class Config:
    timezone: str = "Europe/Moscow"
    tick_seconds: int = 30
    collect_at: tuple[str, ...] = ()
    digest_at: str = ""
    digest_limit: int = DEFAULT_LIMIT
    collection_enabled: bool = False
    media_enabled: bool = False
    judging_enabled: bool = False
    bot_enabled: bool = False
    delivery_enabled: bool = False
    cleanup_enabled: bool = False
    chrome: bool = True
    session_size: int = 3
    clip_seconds: int = CLIP_SECONDS
    queue_limit: int = QUEUE_LIMIT
    media_bytes: int = MAX_MEDIA_BYTES
    resume_percent: int = 80
    daily_calls: int = 0
    model: str = MODEL
    manual_review: bool = False

    @property
    def zone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.timezone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Укажите часовой пояс IANA в timezone") from None

    def enabled(self, permissions: Permissions) -> dict[str, bool]:
        return {
            "collector": self.collection_enabled and bool(self.collect_at) and permissions.collect,
            "media": self.media_enabled,
            "judge": self.judging_enabled and self.daily_calls > 0 and permissions.use_codex,
            "bot": self.bot_enabled and permissions.poll,
            "sender": self.delivery_enabled and permissions.send,
        }

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.is_file():
            raise ValueError("Сначала выполните reels runtime init для этой базы")
        if not is_private(path, allow_read=True):
            raise ValueError("Нужен обычный runtime.toml без прав на запись для других")
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8"))
        except (ValueError, RecursionError):
            raise ValueError("Проверьте синтаксис runtime.toml") from None
        options = {f.name: f.default for f in fields(cls)}
        if data.keys() - options.keys():
            raise ValueError("Неизвестный параметр в runtime.toml")
        if "collect_at" in data:
            if not isinstance(data["collect_at"], list):
                raise ValueError("collect_at должен быть списком времени")
            data["collect_at"] = tuple(data["collect_at"])
        for key, value in data.items():
            if type(value) is not type(options[key]):
                raise ValueError(f"Неверный тип параметра {key}")
        config = cls(**data)
        config.validate()
        return config

    def validate(self) -> None:
        _ = self.zone
        if self.manual_review and (self.judging_enabled or self.digest_at or self.delivery_enabled):
            raise ValueError("Для ручного просмотра выключите оценку, подборку и доставку")
        check_model(self.model)
        times = self.collect_at + ((self.digest_at,) if self.digest_at else ())
        for clock in times:
            if not isinstance(clock, str) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", clock):
                raise ValueError("Время в расписании должно быть в формате ЧЧ:ММ")
        if len(set(self.collect_at)) != len(self.collect_at):
            raise ValueError("Время начала сеансов не должно повторяться")
        for key, low, high in (
            ("session_size", 1, TARGET),
            ("clip_seconds", 2, 90),
            ("tick_seconds", 1, 3600),
            ("resume_percent", 1, 99),
            ("daily_calls", 0, 2**63 - 1),
            ("queue_limit", 1, 2**63 - 1),
            ("media_bytes", 1, 2**63 - 1),
            ("digest_limit", 1, 2**63 - 1),
        ):
            if not low <= getattr(self, key) <= high:
                raise ValueError(f"Укажите {key} от {low} до {high}")


@dataclass(frozen=True)
class Location:
    root: Path
    trial: str | None

    @classmethod
    def current(cls, trial: str | None, *, create: bool = False) -> "Location":
        root = data_root()
        trial_directory(root, trial, create=create)
        return cls(root, trial)

    @property
    def data(self) -> Path:
        return trial_directory(self.root, self.trial, create=False)

    @property
    def database(self) -> Path:
        path = self.data / "reels.sqlite3"
        if is_link(path) or not path.is_file():
            raise ValueError("Нет базы запуска. Проверьте --trial и выполните reels runtime init")
        return path

    @property
    def config(self) -> Path:
        return self.data / "runtime.toml"

    def binding(self) -> Settings:
        settings = Settings.load(self.root / "telegram.json")
        if settings.trial != self.trial:
            raise ValueError("Режим --trial должен совпадать с привязкой бота")
        return settings

    def initialize(self) -> dict[str, object]:
        with open_database(self.data / "reels.sqlite3"):
            pass
        try:
            with self.config.open("xb") as out:
                make_private(self.config, fd=out.fileno())
                out.write(files(__package__).joinpath("runtime.toml").read_bytes())
        except FileExistsError:
            Config.load(self.config)
            created = False
        else:
            created = True
        return {"config": str(self.config), "created": created}
