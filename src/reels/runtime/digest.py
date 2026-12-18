"""Локальная сборка карточек. Сетевые вызовы остаются у отдельных процессов."""

from datetime import date

from reels.adapters.sqlite.database import open_database, read_database
from reels.adapters.sqlite.digest import daily_digest, saved_digest
from reels.application.judge import MODEL
from reels.application.probe import FRAME_COUNT
from reels.domain.digest import DEFAULT_LIMIT, Counter, Entry, select
from reels.runtime.bot import Settings
from reels.runtime.paths import data_root, trial_directory


def _demo() -> dict[str, object]:
    shots = [(tuple(float(i == j) for i in range(3)),) * FRAME_COUNT for j in range(3)]
    entries = [
        Entry(1, "A", 0.9, shots[0], {"views": Counter(100, 3600)}),
        Entry(2, "A", 0.9, shots[0], {"views": Counter(200, 3600)}),
        Entry(3, "B", 0.8, shots[1], {}),
        Entry(4, "C", 0.7, shots[2], {}),
    ]
    chosen = select(entries, {}, DEFAULT_LIMIT)
    return {
        "mode": "digest-demo",
        "eligible": len(entries),
        "shows": chosen.shows,
        "copies": [{"show": show, "of": original} for show, original in chosen.copies.items()],
    }


def digest(
    action: str,
    *,
    trial: str | None = None,
    limit: int = DEFAULT_LIMIT,
    model: str = MODEL,
    day: date | None = None,
) -> dict[str, object]:
    if action == "demo":
        return _demo()
    if action not in ("preview", "build", "status"):
        raise ValueError("Неизвестная команда подборки")
    root = data_root()
    settings = Settings.load(root / "telegram.json")
    if settings.trial != trial:
        raise ValueError("Режим --trial должен совпадать с привязкой бота")
    path = trial_directory(root, trial, create=False) / "reels.sqlite3"
    if not path.is_file():
        raise ValueError("Не найдена база привязанного чата")
    day = day or date.today()
    save = action == "build"
    connect = open_database if save else read_database
    with connect(path) as db:
        if action == "status":
            db.execute("BEGIN")
            report = saved_digest(db, settings.owner, day) or {
                "day": day.isoformat(),
                "saved": False,
            }
        else:
            report = daily_digest(
                db, settings.owner, day, limit=limit, model=model, trial=trial, save=save
            )
        return {"mode": "digest-" + action, **report}
