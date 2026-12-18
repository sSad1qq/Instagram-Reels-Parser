"""Возвращаем копию тестовой базы к структуре до появления текстовых причин."""

import sqlite3
from importlib.resources import files


def with_scene_defaults(table: str, rows: list[tuple[object, ...]]) -> list[tuple[object, ...]]:
    defaults: dict[str, tuple[object, ...]] = {
        "preference_versions": ("examples",),
        "preference_decisions": (None, None),
        "judgments": (None, None),
    }
    return [(*row, *defaults.get(table, ())) for row in rows]


def remove_scene_changes(db: sqlite3.Connection) -> None:
    db.executescript(
        "DROP TABLE scene_features; DROP TABLE preference_exclusions;"
        "ALTER TABLE preference_versions DROP COLUMN focus;"
        "ALTER TABLE preference_decisions DROP COLUMN scene_positive;"
        "ALTER TABLE preference_decisions DROP COLUMN scene_negative;"
        "ALTER TABLE judgments DROP COLUMN interaction;"
        "ALTER TABLE judgments DROP COLUMN adult_flirt;"
    )


def remove_telegram_changes(db: sqlite3.Connection) -> None:
    remove_scene_changes(db)
    script = files("reels.adapters.sqlite").joinpath("006_feedback.sql").read_text()
    view = script[script.index("CREATE VIEW current_feedback") :]
    db.executescript(
        "DROP TABLE active_reviews;"
        "DROP VIEW current_feedback; DROP TABLE feedback_prompts; DROP TABLE feedback_reasons;"
        + view
    )
