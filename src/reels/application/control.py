"""Команды владельца и сводка без содержимого роликов и служебных данных."""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from reels.application.feedback import CUSTOM_REASON, RATINGS

Command = Literal["status", "pause", "resume", "help", "pair"]


@dataclass(frozen=True)
class Status:
    enabled: bool
    source_pause: str | None
    shows: int
    unique: int
    skipped: int
    last: datetime | None
    jobs: dict[str, int]
    paused_stages: int
    deliveries: dict[str, int]
    ratings: dict[str, int]
    judge_pause: str | None
    judge_calls: int


def judge_notice(reason: str) -> str:
    if reason == "quota_exhausted":
        return "Лимит Codex исчерпан. Очередь сохранена. После сброса проверь один ролик."
    return "Для оценки нужен вход в Codex через ChatGPT на компьютере. Очередь сохранена."


def source_message(reason: str) -> str:
    # Не пересылаем произвольное содержимое поля из базы.
    if "вход" in reason.lower() or "ручной провер" in reason.lower():
        return "Проверь вход в Instagram на компьютере."
    if reason == "Лента не меняется":
        return "Лента Instagram не меняется."
    if "окно" in reason.lower():
        return "Проверь окно браузера."
    return "Проверь причину остановки на компьютере."


def reply(
    command: Command, status: Status, *, active: bool, trial: str | None, scheduled: bool = False
) -> str:
    lines = [f"Тест · {trial}"] if trial else []
    if command in ("help", "pair"):
        lines.extend(
            (
                "Управление сбором Reels",
                "/status — состояние и статистика",
                "/pause — остановиться перед следующим показом",
                "/resume — снять ручную паузу",
                "/review — сверить спорные отправки",
                "/review feed — оценить один новый ролик из ленты",
                "/review reels — начать проверку. После оценки пришлю следующий ролик.",
                f"После «{RATINGS['no']}» выбери причину или нажми «{CUSTOM_REASON}» "
                "и ответь на вопрос.",
                "/review history НОМЕР — история оценок и причин",
                "Пришли ссылку на Reel для оценки или /example ССЫЛКА заметка.",
                "Чтобы изменить оценку, нажми другую кнопку под роликом.",
            )
        )
        return "\n".join(lines)

    if not status.enabled:
        lines.append("⏸ Ручная пауза включена")
        if active:
            lines.append("Сборщик дождётся /resume перед следующим показом.")
    elif command == "resume":
        lines.append("Ручная пауза снята.")
    if status.source_pause:
        lines.append("⚠️ Источник на паузе. " + source_message(status.source_pause))
        lines.append("Для проверки запусти collect с --resume.")
    elif status.enabled and active:
        lines.append("🟢 Сборщик запущен")
    if scheduled:
        lines.append("Сбор по расписанию включён.")
    elif not active:
        lines.append("Сборщик не запущен. Для новой партии запусти collect.")

    if command == "status":
        last = status.last.strftime("%d.%m.%Y %H:%M:%S UTC") if status.last else "ещё не было"
        jobs = status.jobs
        lines.extend(
            (
                "",
                f"Показов — {status.shows}",
                f"Уникальных роликов — {status.unique}",
                f"Повторов — {status.shows - status.skipped - status.unique}",
                f"Пропусков — {status.skipped}",
                f"Последний успешный показ — {last}",
                "",
                f"В очереди — {jobs.get('pending', 0)}",
                f"В работе — {jobs.get('running', 0)}",
                f"Выполнено заданий — {jobs.get('done', 0)}",
                f"На проверке — {jobs.get('review', 0)}",
                f"Нужен новый захват — {jobs.get('needs_capture', 0)}",
            )
        )
        if status.paused_stages:
            lines.append(f"Этапов обработки на паузе — {status.paused_stages}")
        if status.judge_calls or status.judge_pause:
            lines.append(f"Вызовов Codex — {status.judge_calls}")
        if status.judge_pause:
            lines.append(judge_notice(status.judge_pause))
        cards = status.deliveries
        lines.extend(
            (
                "",
                "Карточки Reels",
                f"Ожидают отправки — {cards.get('pending', 0)}",
                f"Отправляется — {cards.get('sending', 0)}",
                f"Отправлено — {cards.get('sent', 0)}",
                f"Отклонено — {cards.get('failed', 0)}",
                f"Нет подтверждения — {cards.get('unknown', 0)}",
            )
        )
        if cards.get("unknown") or cards.get("failed"):
            lines.append("Сверить отправки — /review")
        ratings = status.ratings
        if ratings:
            lines.extend(
                (
                    "",
                    "Оценки роликов",
                    *(f"{label} — {ratings.get(key, 0)}" for key, label in RATINGS.items()),
                    f"Без оценки — {ratings.get('unrated', 0)}",
                    "Ручная оценка — /review reels",
                )
            )
    return "\n".join(lines)
