"""Локальный отбор. Привязка определяет получателя, связь с Telegram не нужна."""

from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.feed import feed_status
from reels.adapters.sqlite.jobs import JobQueue
from reels.adapters.sqlite.preferences import (
    configure,
    preferences_status,
    prepare_scenes,
    select_batch,
)
from reels.application.probe import FRAME_COUNT
from reels.domain.preferences import Example, Signature, evaluate
from reels.runtime.bot import Settings
from reels.runtime.locks import process_lock
from reels.runtime.paths import data_root, trial_directory


def _demo() -> dict[str, object]:
    first = Signature(((1.0, 0.0),) * FRAME_COUNT, None)
    other = Signature(((0.0, 1.0),) * FRAME_COUNT, None)
    examples = [Example("A", True, first), Example("B", False, other)]
    return {
        "mode": "preferences-demo",
        "cold_start": evaluate(first, []).action,
        "similar": evaluate(first, examples).action,
        "different": evaluate(other, examples).action,
    }


def preferences(
    action: str,
    *,
    trial: str | None = None,
    limit: int = 50,
    explore: bool = False,
    focus: str | None = None,
    exclude: int | None = None,
    include: int | None = None,
) -> dict[str, object]:
    if action == "demo":
        return _demo()
    root = data_root()
    settings = Settings.load(root / "telegram.json")
    if settings.trial != trial:
        raise ValueError("Режим --trial должен совпадать с привязкой бота")
    data = trial_directory(root, trial, create=False)
    path = data / "reels.sqlite3"
    if not path.is_file():
        raise ValueError("Не найдена база привязанного чата")
    if action in ("status", "feed"):
        with read_database(path) as db:
            db.execute("BEGIN")
            if action == "feed":
                return {"mode": "preferences-feed", **feed_status(db, settings.owner, limit)}
            return {"mode": "preferences-status", **preferences_status(db, settings.owner, limit)}
    if action not in ("select", "configure", "scenes"):
        raise ValueError("Неизвестная команда отбора")
    with process_lock(data / "media.lock"), open_database(path) as db:
        if action == "configure":
            if focus is None and exclude is None and include is None:
                raise ValueError("Укажите --focus, --exclude или --include")
            version = configure(db, settings.owner, focus=focus, exclude=exclude, include=include)
            return {"mode": "preferences-configure", "version": version}
        if action == "scenes":
            from reels.adapters.media.scene import available, scene_vector

            if not available():
                raise ValueError("Для признаков сцен нужен Mac с установленным Swift")
            report = prepare_scenes(db, settings.owner, data / "artifacts", limit, scene_vector)
            return {"mode": "preferences-scenes", **report}
        result = select_batch(JobQueue(db), settings.owner, limit, explore=explore)
        return {"mode": "preferences-select", **result}
