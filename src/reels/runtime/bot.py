"""Настройка и отдельный процесс управления. Браузер и обработчики здесь не нужны."""

import json
import os
import secrets
import sqlite3
import sys
import warnings
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from getpass import GetPassWarning, getpass
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic, sleep

from reels.adapters.sqlite.control import (
    local_command,
    next_offset,
    process_choice,
    process_reason,
    process_request,
    process_review,
    process_update,
    take_judge_notice,
)
from reels.adapters.sqlite.database import open_database
from reels.adapters.sqlite.feed import feed_status
from reels.adapters.sqlite.feedback import Feedback
from reels.adapters.sqlite.runtime import take_source_notice
from reels.adapters.telegram.api import Callback, Telegram, TelegramError, TemporaryError, Update
from reels.adapters.telegram.feedback import keyboard, parse_choice
from reels.application.control import Command, Status, judge_notice, reply, source_message
from reels.application.feedback import Answer, Card, Request
from reels.application.outbox import Review
from reels.private import is_link, is_private, make_private
from reels.runtime.cards import send_card_message, video_for_card
from reels.runtime.locks import collector_active, lock_active, process_lock
from reels.runtime.paths import data_root, trial_directory


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    owner: int
    trial: str | None

    def save(self, path: Path, *, exclusive: bool = False) -> None:
        if is_link(path):
            raise ValueError("Файл привязки Telegram не должен быть ссылкой")
        temp: Path | None = None
        try:
            with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
                temp = Path(out.name)
                make_private(temp, fd=out.fileno())
                json.dump(asdict(self), out)
                out.flush()
                os.fsync(out.fileno())
            # На Windows для замены файла нужно предварительно закрыть дескриптор.
            if exclusive:
                # Мастер может только создать привязку, даже если файл появился во время входа.
                path.hardlink_to(temp)
            else:
                temp.replace(path)
        finally:
            if temp is not None:
                temp.unlink(missing_ok=True)

    @classmethod
    def load(cls, path: Path) -> "Settings":
        if not path.exists():
            raise ValueError("Сначала выполните reels bot setup")
        if not is_private(path):
            if os.name == "nt":
                raise ValueError("Ограничьте доступ к telegram.json своей учётной записью Windows")
            raise ValueError("Нужен личный файл telegram.json с правами 600")
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if (
                isinstance(data, dict)
                and isinstance(data.get("token"), str)
                and type(data.get("owner")) is int
                and data["owner"] > 0
                and "trial" in data
                and (data["trial"] is None or isinstance(data["trial"], str))
            ):
                return cls(data["token"], data["owner"], data["trial"])
        except (ValueError, RecursionError):
            pass
        raise ValueError("Повреждены настройки Telegram. Повторите reels bot setup")


def _pair(
    db: sqlite3.Connection,
    api: Telegram,
    bot_id: int,
    username: str,
    *,
    link: Callable[[str], None] | None = None,
) -> int:
    key = secrets.token_urlsafe(18)
    url = f"https://t.me/{username}?start={key}"
    if link is not None:
        link(url)
    else:
        print(
            f"Откройте эту ссылку в своём Telegram и нажмите «Запустить» в личном чате.\n"
            f"{url}\n"
            f"Ссылка действует 5 минут. Никому её не пересылайте.\n"
            f"Если ссылка не открылась, отправьте @{username} сообщение /start {key}",
            flush=True,
        )
    deadline = monotonic() + 300
    while monotonic() < deadline:
        for event in api.updates(next_offset(db, bot_id), timeout=10):
            if monotonic() >= deadline:
                break
            if event.sender and event.text == f"/start {key}":
                process_update(db, bot_id, event.number, "pair")
                return event.sender
            # До привязки команды не исполняются, даже если их отправил будущий владелец.
            process_update(db, bot_id, event.number, None)
    if link is not None:
        raise ValueError("Срок ссылки истёк. Повторите привязку в мастере.")
    raise ValueError("Срок привязки истёк. Повторите reels bot setup")


def _setup(root: Path, trial: str | None) -> None:
    data = trial_directory(root, trial)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("Для скрытого ввода откройте Терминал на компьютере")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            token = getpass("Токен отдельного бота из BotFather (ввод скрыт) — ").strip()
        except (GetPassWarning, EOFError):
            raise ValueError("Не удалось прочитать токен со скрытым вводом") from None
    api = Telegram(token)
    bot_id, username = api.identity()
    with open_database(data / "reels.sqlite3") as db:
        owner = _pair(db, api, bot_id, username)
    Settings(token, owner, trial).save(root / "telegram.json")
    print("Личный чат привязан. Запуск — reels bot run", flush=True)


def _send(
    api: Telegram, owner: int, text: str, card: Card | None, video: bytes | None = None
) -> int:
    def send() -> int:
        if card:
            return send_card_message(api, owner, text, card, video)
        return api.send(owner, text)

    try:
        return send()
    except TemporaryError as exc:
        # 429 явно отклоняет запрос. При тайм-ауте доставка неизвестна.
        if not exc.retry_after:
            raise
        sleep(exc.retry_after)
        return send()


def _edit(api: Telegram, owner: int, message_id: int, card: Card) -> None:
    try:
        api.edit(owner, message_id, card)
    except TelegramError as exc:
        print("Не удалось обновить кнопки. Проверьте историю.", file=sys.stderr, flush=True)
        if isinstance(exc, TemporaryError) and exc.retry_after:
            sleep(exc.retry_after)


def _confirm(
    db: sqlite3.Connection,
    api: Telegram,
    owner: int,
    callback: Callback,
    answer: Answer,
    prefix: str,
) -> None:
    # Даже если срок всплывающего ответа истёк, обновляем кнопки исходной карточки.
    try:
        api.answer(callback.query_id, answer.text, alert=answer.alert)
    except TelegramError as exc:
        print("Telegram не подтвердил уведомление о нажатии.", file=sys.stderr, flush=True)
        if isinstance(exc, TemporaryError) and exc.retry_after:
            sleep(exc.retry_after)
    if answer.card and answer.prompt:
        try:
            prompt_id = api.ask_reason(owner, callback.message_id, prefix + answer.prompt)
            Feedback(db, owner).bind_prompt(answer.card, callback.bot_id, prompt_id)
        except TelegramError as exc:
            print("Telegram не подтвердил вопрос о причине.", file=sys.stderr, flush=True)
            if isinstance(exc, TemporaryError) and exc.retry_after:
                sleep(exc.retry_after)
    elif answer.card and callback.markup != keyboard(answer.card):
        _edit(api, owner, callback.message_id, answer.card)


def _control_reply(
    db: sqlite3.Connection,
    data: Path,
    command: Command,
    status: Status,
    trial: str | None,
    owner: int | None,
) -> str:
    scheduled = lock_active(data / "runtime-run.lock") and lock_active(
        data / "runtime-collector.lock"
    )
    text = reply(command, status, active=collector_active(data), trial=trial, scheduled=scheduled)
    if command != "status" or owner is None:
        return text
    stats = feed_status(db, owner, 50)
    if lock_active(data / "adaptive-feed.lock"):
        text += "\n\nНастройка ленты по оценкам включена."
    if lock_active(data / "apply-interests.lock"):
        if lock_active(data / "reject-mismatches.lock"):
            text += (
                "\nЕсли Instagram покажет кнопки интереса, учту твои оценки."
                "\nВ режиме english-innuendo также нажму «Не интересно», если есть метка ИИ,"
                " уверенно распознан другой язык или Codex подтвердил, что ролик не подходит."
            )
        else:
            text += "\nЕсли Instagram покажет кнопки интереса, учту только твои оценки."
    if lock_active(data / "auto-dialogues.lock"):
        text += "\nАвтоотправка включена. Присылаю диалоги после проверки Codex."
    if stats["shows"]:
        text += (
            f"\nИз последних {stats['shows']} показов ленты записано {stats['captured']}."
            f"\nДоступно для оценки — {stats['available']}. Команда /review feed"
        )
    return text


def poll(
    db: sqlite3.Connection,
    api: Telegram,
    settings: Settings,
    bot_id: int,
    username: str,
    data: Path,
    *,
    notify_source: bool = False,
) -> None:
    prefix = f"Тест · {settings.trial}\n" if settings.trial else ""
    feedback = Feedback(db, settings.owner)

    def respond(label: str, text: str, card: Card | None = None) -> None:
        # Состояние уже сохранено. При потере подтверждения не шлём второй ответ.
        video = (
            video_for_card(db, data / "artifacts", card.code)
            if card and label == "review"
            else None
        )
        try:
            number = _send(api, settings.owner, text, card, video)
            if card:
                feedback.bind(card, bot_id, number)
        except TelegramError as exc:
            print("Ответ бота не подтверждён. Запросите /status.", file=sys.stderr, flush=True)
            if isinstance(exc, TemporaryError) and exc.retry_after:
                sleep(exc.retry_after)
        else:
            print(f"Telegram подтвердил ответ на /{label}.", flush=True)

    def continue_review(after: int, confirmation: str = "") -> None:
        # Нажатие или ответ на вопрос уже учтены. Второй команды от владельца нет.
        following = feedback.request(Request("reels", cursor=after))
        heading = confirmation + "\n\n" if confirmation else ""
        respond("review", prefix + heading + following.text, following.card)

    if notify_source and (reason := take_source_notice(db)):
        try:
            _send(api, settings.owner, prefix + "Сбор на паузе. " + source_message(reason), None)
        except TelegramError:
            print("Уведомление о паузе не подтверждено. Запросите /status.", file=sys.stderr)
    if reason := take_judge_notice(db):
        try:
            _send(api, settings.owner, prefix + judge_notice(reason), None)
        except TelegramError:
            print("Уведомление о паузе не подтверждено. Запросите /status.", file=sys.stderr)
    offset = next_offset(db, bot_id)
    for event in api.updates(offset):
        if event.number < offset:
            continue
        if callback := event.callback:
            if event.sender != settings.owner or callback.bot_id != bot_id:
                process_update(db, bot_id, event.number, None)
                continue
            result = process_choice(
                db,
                bot_id,
                event.number,
                settings.owner,
                callback.message_id,
                parse_choice(callback.data),
            )
            if result:
                _confirm(db, api, settings.owner, callback, result, prefix)
                if result.next_after is not None:
                    continue_review(result.next_after)
            continue
        explanation = None
        if (
            event.sender == settings.owner
            and event.reply_to
            and event.reply_to[0] == bot_id
            and not event.text.lstrip().startswith("/")
        ):
            explanation = process_reason(
                db, bot_id, event.number, settings.owner, event.reply_to[1], event.text
            )
        command = event.command(settings.owner, username)
        if explanation:
            message_id, result = explanation
            if result.card:
                _edit(api, settings.owner, message_id, result.card)
            if result.next_after is not None:
                continue_review(result.next_after, result.text)
            else:
                respond("feedback", prefix + result.text)
        elif isinstance(command, Request):
            result = process_request(db, bot_id, event.number, settings.owner, command)
            if not result:
                continue
            label = "example" if command.action == "example" else "review"
            respond(label, prefix + result.text, result.card)
        elif isinstance(command, Review):
            answer = process_review(db, bot_id, event.number, settings.owner, command)
            if answer is None:
                continue
            respond("review", prefix + answer)
        else:
            status = process_update(db, bot_id, event.number, command, owner=settings.owner)
            if command is None or status is None:
                continue
            text = _control_reply(db, data, command, status, settings.trial, settings.owner)
            respond(command, text)


def _run(root: Path) -> None:
    settings = Settings.load(root / "telegram.json")
    data = trial_directory(root, settings.trial, create=False)
    if not (data / "reels.sqlite3").is_file():
        raise ValueError("База привязанного чата не найдена. Проверьте каталог данных")
    api = Telegram(settings.token)
    with open_database(data / "reels.sqlite3") as db:
        mode = f"тест {settings.trial}" if settings.trial else "рабочая база"
        identity = None
        delay = 1
        while True:
            try:
                if identity is None:
                    identity = api.identity()
                    print(f"Бот запущен ({mode}). Для остановки нажмите Ctrl+C.", flush=True)
                poll(db, api, settings, *identity, data)
                delay = 1
            except TemporaryError as exc:
                wait = max(delay, exc.retry_after)
                print(f"Нет связи с Telegram. Повтор через {wait} с.", file=sys.stderr, flush=True)
                sleep(wait)
                delay = min(delay * 2, 60)


def _demo() -> None:
    with TemporaryDirectory() as work:
        path = Path(work) / "demo.sqlite3"
        with open_database(path) as db:
            events = (
                Update(1, 7, "/pause"),
                Update(2, 8, "/resume"),
                Update(3, 7, "/resume"),
                Update(1, 7, "/pause"),
            )
            for event in events:
                command = event.command(7, "demo_bot")
                assert not isinstance(command, (Review, Request))
                result = process_update(db, 10, event.number, command)
                if result and command:
                    print(reply(command, result, active=False, trial="demo"))
        with open_database(path) as db:
            print(reply("status", local_command(db, "status"), active=False, trial="demo"))


def bot(action: str, trial: str | None) -> None:
    if action == "demo":
        _demo()
        return
    root = data_root()
    if action in ("setup", "run"):
        with process_lock(root / "bot.lock", ValueError("Бот уже запущен")):
            if action == "setup":
                with process_lock(root / "sender.lock", ValueError("Остановите отправитель")):
                    _setup(root, trial)
            else:
                _run(root)
        return
    command: Command
    if action == "pause":
        command = "pause"
    elif action == "resume":
        command = "resume"
    else:
        command = "status"
    data = trial_directory(root, trial, create=False)
    if not (data / "reels.sqlite3").is_file():
        raise ValueError("Для управления нужна существующая база")
    with open_database(data / "reels.sqlite3") as db:
        print(_control_reply(db, data, command, local_command(db, command), trial, None))
