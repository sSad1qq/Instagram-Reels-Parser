"""Локальная разметка вымышленного примера и выбор показа для ручной проверки."""

from pathlib import Path
from tempfile import TemporaryDirectory

from reels.adapters.sqlite.control import process_choice, process_request
from reels.adapters.sqlite.database import SCHEMA_VERSION, open_database
from reels.adapters.sqlite.feedback import Feedback
from reels.application.feedback import Choice, Request, description
from reels.runtime.bot import Settings
from reels.runtime.paths import data_root, trial_directory


def feedback_demo() -> dict[str, object]:
    with TemporaryDirectory() as work:
        path = Path(work) / "demo.sqlite3"
        with open_database(path) as db:
            request = Request("example", code="Demo_01x")
            answer = process_request(db, 10, 1, 7, request)
            assert answer and answer.card
            card = answer.card
            Feedback(db, 7).bind(card, 10, 123)
            miss = process_choice(db, 10, 2, 7, 123, Choice(card.key, "no"))
            assert miss and miss.card
            reason = Choice(card.key, "views", miss.card.revision)
            process_choice(db, 10, 3, 7, 123, reason)
            process_choice(db, 10, 4, 7, 123, Choice(card.key, "yes"))
        with open_database(path) as db:
            replay = process_choice(db, 10, 3, 7, 123, reason)
            current = Feedback(db, 7).current(card.code)
            assert current
            return {
                "mode": "feedback-demo",
                "schema_version": SCHEMA_VERSION,
                "history": [
                    description(row[0], row[1])
                    for row in db.execute("SELECT rating, reason FROM feedback_events ORDER BY id")
                ],
                "current": description(current["rating"], current["reason"]),
                "duplicate_ignored": replay is None,
            }


def request_review(show: int, trial: str | None) -> None:
    root = data_root()
    settings = Settings.load(root / "telegram.json")
    if settings.trial != trial:
        raise ValueError("Режим --trial должен совпадать с привязкой бота")
    path = trial_directory(root, trial, create=False) / "reels.sqlite3"
    if not path.is_file():
        raise ValueError("Не найдена база привязанного чата")
    with open_database(path) as db:
        Feedback(db, settings.owner).request_review(show)
    print("Показ зарегистрирован. Ролики без окончательной оценки доступны в /review reels.")
