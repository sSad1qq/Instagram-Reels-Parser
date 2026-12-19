"""Подключение и последовательное обновление локальной схемы."""

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from importlib.resources import files
from pathlib import Path

from reels.private import is_link, make_private

_APPLICATION_ID = 0x5245454C  # REEL
_MIGRATIONS = (
    "001_storage.sql",
    "002_jobs.sql",
    "003_collector.sql",
    "004_bot_control.sql",
    "005_outbox.sql",
    "006_feedback.sql",
    "007_media.sql",
    "008_preferences.sql",
    "009_judge.sql",
    "010_digest.sql",
    "011_runtime.sql",
    "012_recovery.sql",
    "013_telegram.sql",
    "014_review.sql",
    "015_scenes.sql",
)
SCHEMA_VERSION = len(_MIGRATIONS)
_TABLES = {
    "publications",
    "shows",
    "show_authors",
    "measurements",
    "detail_checks",
    "jobs",
    "job_pauses",
    "captures",
    "artifacts",
    "collector_pause",
    "control_settings",
    "bot_updates",
    "deliveries",
    "delivery_attempts",
    "feedback_items",
    "feedback_messages",
    "feedback_events",
    "feedback_prompts",
    "feedback_reasons",
    "active_reviews",
    "media_features",
    "media_frames",
    "scene_features",
    "preference_exclusions",
    "transcripts",
    "preference_versions",
    "preference_examples",
    "preference_decisions",
    "judgments",
    "judge_calls",
    "digests",
    "digest_items",
    "runtime_schedule",
    "runtime_sessions",
    "runtime_pressure",
    "runtime_source_notice",
    "runtime_calls",
    "runtime_events",
    "recovery_hold",
}


@contextmanager
def transaction(db: sqlite3.Connection) -> Iterator[None]:
    """Запись показа может быть частью общей транзакции сборщика."""
    nested = db.in_transaction
    db.execute("SAVEPOINT reels_write" if nested else "BEGIN IMMEDIATE")
    try:
        yield
        db.execute("RELEASE reels_write" if nested else "COMMIT")
    except BaseException:
        if db.in_transaction:
            if nested:
                db.execute("ROLLBACK TO reels_write")
                db.execute("RELEASE reels_write")
            else:
                db.execute("ROLLBACK")
        raise


def _migrate(db: sqlite3.Connection) -> None:
    with transaction(db):
        version = db.execute("PRAGMA user_version").fetchone()[0]
        app_id = db.execute("PRAGMA application_id").fetchone()[0]
        if version == 0:
            if app_id or db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                raise ValueError("Для новой базы Reels нужен пустой файл")
            db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
        elif app_id != _APPLICATION_ID:
            raise ValueError("Файл не является базой Reels")
        elif not 1 <= version <= SCHEMA_VERSION:
            raise ValueError(f"Неподдерживаемая версия базы Reels — {version}")
        for number, name in enumerate(_MIGRATIONS[version:], version + 1):
            db.executescript(files(__package__).joinpath(name).read_text(encoding="utf-8"))
            db.execute(f"PRAGMA user_version = {number}")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
        if not _TABLES <= tables:
            raise ValueError("В базе Reels отсутствуют обязательные таблицы")


def require_active(db: sqlite3.Connection) -> None:
    if db.execute("SELECT 1 FROM recovery_hold").fetchone():
        raise ValueError("Запись заблокирована до сверки. Выполните reels recovery status")


@contextmanager
def open_database(path: Path, *, recovery: bool = False) -> Iterator[sqlite3.Connection]:
    """Один процесс открывает своё подключение. Ожидание занятой БД ограничено."""
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        if is_link(path) or not path.is_file():
            raise ValueError("Для базы Reels нужен обычный файл без символической ссылки") from None
    else:
        make_private(path)
    with closing(sqlite3.connect(path, timeout=3.0, autocommit=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        _migrate(db)
        if not recovery:
            require_active(db)
        yield db


@contextmanager
def read_connection(path: Path, *, allow_older: bool = False) -> Iterator[sqlite3.Connection]:
    """Проверка не создаёт БД и не переводит старую схему на новую версию."""
    if is_link(path) or not path.is_file():
        raise ValueError("Нужен существующий файл базы Reels")
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, autocommit=True)) as db:
        db.row_factory = sqlite3.Row
        if db.execute("PRAGMA application_id").fetchone()[0] != _APPLICATION_ID:
            raise ValueError("Файл не является базой Reels")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version != SCHEMA_VERSION and not (allow_older and 1 <= version < SCHEMA_VERSION):
            raise ValueError("Для проверки нужна текущая версия базы")
        yield db


@contextmanager
def read_database(path: Path, *, allow_older: bool = False) -> Iterator[sqlite3.Connection]:
    """Полная проверка нужна при открытии каталога, но не для каждого кадра."""
    with read_connection(path, allow_older=allow_older) as db:
        if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ValueError("Нарушена целостность базы")
        if db.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("Нарушены связи между таблицами")
        yield db
