"""Явный запуск отправителя. Только привязанный чат и соответствующая ему база."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

from reels.adapters.instagram.fields import reel_url
from reels.adapters.sqlite.control import review
from reels.adapters.sqlite.database import SCHEMA_VERSION, open_database, transaction
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.outbox import Outbox
from reels.adapters.sqlite.storage import save_sample
from reels.adapters.synthetic import synthetic_observation
from reels.adapters.telegram.api import Telegram, TelegramError, TemporaryError
from reels.application.feedback import Card
from reels.application.outbox import Delivery, parse_review
from reels.application.probe import Sample
from reels.runtime.bot import Settings
from reels.runtime.cards import send_card_message, video_for_card
from reels.runtime.locks import process_lock
from reels.runtime.paths import data_root, trial_directory


class DeliveryBlocked(Exception):
    """Запрос отложен или требуется решение владельца."""


@dataclass(frozen=True)
class SentCard:
    bot_id: int
    message_id: int
    card: Card


def send_one(
    outbox: Outbox, send: Callable[[Delivery], int | SentCard], delivery_id: int | None = None
) -> Delivery | None:
    delivery = outbox.claim(delivery_id)
    if delivery is None:
        return None
    try:
        # Единственный сетевой вызов. К этому моменту sending уже виден другим процессам.
        receipt = send(delivery)
    except TemporaryError as exc:
        if exc.retry_after:
            return outbox.finish(delivery, "rate_limited", retry_after=exc.retry_after)
        return outbox.finish(delivery, "unknown")
    except TelegramError:
        return outbox.finish(delivery, "rejected")
    except BaseException:
        outbox.finish(delivery, "interrupted")
        raise
    if isinstance(receipt, SentCard):
        with transaction(outbox.db):
            if receipt.card.code != delivery.reel_code:
                raise ValueError("Кнопки принадлежат другому ролику")
            saved = outbox.finish(delivery, "sent", message_id=receipt.message_id)
            Feedback(outbox.db, outbox.recipient).bind(
                receipt.card, receipt.bot_id, receipt.message_id
            )
            return saved
    return outbox.finish(delivery, "sent", message_id=receipt)


def _demo() -> None:
    calls = 0

    def disconnect(delivery: Delivery) -> int:
        nonlocal calls
        calls += 1
        raise TemporaryError()

    obs = synthetic_observation()
    obs = replace(obs, source_url=reel_url(obs.reel_code))
    with TemporaryDirectory() as work:
        path = Path(work) / "demo.sqlite3"
        with open_database(path) as db:
            save_sample(db, obs.session_id, Sample(1, obs, None))
            outbox = Outbox(db, 7)
            first = outbox.enqueue(1, "Проверка потери ответа", trial="demo")
            send_one(outbox, disconnect)
        with open_database(path) as db:
            outbox = Outbox(db, 7)
            outbox.recover()
            again = outbox.enqueue(1, "Повтор после перезапуска", trial="demo")
            send_one(outbox, disconnect)
            result = {
                "mode": "sender-demo",
                "schema_version": SCHEMA_VERSION,
                "same_delivery": first.id == again.id,
                "deliveries": db.execute("SELECT COUNT(*) FROM deliveries").fetchone()[0],
                "calls": calls,
                "state": outbox.get(first.id).state,
                "card": first.text,
                "url": reel_url(first.reel_code),
            }
            print(json.dumps(result, ensure_ascii=False))


def _summary(delivery: Delivery) -> str:
    return f"Карточка №{delivery.id} · {delivery.state} · попыток {delivery.attempts}"


def send_card(
    outbox: Outbox, settings: Settings, delivery_id: int | None, folder: Path
) -> Delivery | None:
    api = Telegram(settings.token)

    def send(delivery: Delivery) -> SentCard:
        card = Feedback(outbox.db, settings.owner).card(delivery.reel_code)
        video = video_for_card(outbox.db, folder, card.code)
        number = send_card_message(api, settings.owner, delivery.text, card, video)
        return SentCard(api.bot_id, number, card)

    return send_one(outbox, send, delivery_id)


def _run(outbox: Outbox, settings: Settings, delivery_id: int | None, folder: Path) -> None:
    while True:
        result = send_card(outbox, settings, delivery_id, folder)
        if result is None:
            if delivery_id is not None:
                result = outbox.get(delivery_id)
                print(_summary(result) + ". Запрос в Telegram не отправлен.")
            elif outbox.blocked_until_ms() is None:
                print("Готовых отправок нет.")
                return
        else:
            print(_summary(result), flush=True)
        if result is None or result.state == "pending":
            until = outbox.blocked_until_ms()
            if until is None:
                raise DeliveryBlocked("Карточка остаётся в очереди. Повторите запуск позже.")
            date = datetime.fromtimestamp((until + 999) // 1000, UTC)
            raise DeliveryBlocked(
                f"Лимит Telegram. Повторите запуск с {date:%d.%m.%Y %H:%M:%S} UTC."
            )
        if result.state != "sent":
            raise DeliveryBlocked("Проверьте /review в личном чате или reels sender review.")
        if delivery_id is not None:
            return
        sleep(1)


def sender(
    action: str,
    *,
    show: int | None = None,
    reason: str = "",
    delivery_id: int | None = None,
    arguments: str = "",
    trial: str | None = None,
    send: bool = False,
    all_ready: bool = False,
) -> None:
    if action == "demo":
        _demo()
        return
    root = data_root()
    if action in ("run", "recover"):
        with process_lock(
            root / "sender.lock", ValueError("Отправитель уже запущен или идёт настройка")
        ):
            settings, path = _bound(root)
            if action == "run":
                if not send or (delivery_id is None) != all_ready:
                    raise ValueError(
                        "Для отправки нужны --send и один из параметров --id или --all"
                    )
                if trial != settings.trial:
                    raise ValueError("Режим --trial должен совпадать с привязкой бота")
            with open_database(path) as db:
                outbox = Outbox(db, settings.owner)
                count = outbox.recover()
                if count or action == "recover":
                    print(f"Прерванных попыток переведено в unknown — {count}")
                if action == "run":
                    _run(outbox, settings, delivery_id, path.parent / "artifacts")
        return
    settings, path = _bound(root)
    with open_database(path) as db:
        outbox = Outbox(db, settings.owner)
        print(f"Тест · {settings.trial}" if settings.trial else "Рабочая база")
        if action == "list":
            rows = db.execute(
                """SELECT s.id, s.reel_code, d.id AS delivery_id, d.state
                   FROM shows s LEFT JOIN deliveries d
                     ON d.reel_code = s.reel_code AND d.recipient_id = ?
                   WHERE s.reel_code IS NOT NULL ORDER BY s.id DESC LIMIT 50""",
                (settings.owner,),
            )
            for row in rows:
                line = f"Показ {row['id']} · {row['reel_code']}"
                if row["delivery_id"]:
                    line += f" · карточка №{row['delivery_id']} · {row['state']}"
                print(line)
        elif action == "enqueue" and show is not None:
            item = outbox.enqueue(show, reason, trial=settings.trial)
            print(_summary(item))
        elif action == "preview" and delivery_id is not None:
            item = outbox.get(delivery_id)
            print(_summary(item), item.text, reel_url(item.reel_code), sep="\n")
        elif action == "review":
            print(review(outbox, parse_review(arguments), "reels sender review"))
        else:
            raise ValueError("Проверьте команду reels sender --help")


def _bound(root: Path) -> tuple[Settings, Path]:
    settings = Settings.load(root / "telegram.json")
    path = trial_directory(root, settings.trial, create=False) / "reels.sqlite3"
    if not path.is_file():
        raise ValueError("Не найдена база привязанного чата")
    return settings, path
