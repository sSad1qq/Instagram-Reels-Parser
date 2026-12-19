"""Подписи и размер текста в сообщениях и всплывающих ответах Telegram."""

from reels.domain.observation import Metric
from reels.domain.statistics import instant, publication_date


def publication_line(raw: str | None) -> str:
    if stamp := instant(raw):
        return f"Опубликовано {stamp:%d.%m.%Y %H:%M} UTC"
    if day := publication_date(raw):
        return f"Опубликовано {day:%d.%m.%Y}"
    return "Дата публикации неизвестна"


def views_line(views: Metric | None) -> str:
    if views is None:
        return "Просмотры — нет данных"
    count = f"{views.value:,}".replace(",", " ")
    return f"Просмотры {'≈' if views.rounded else '—'} {count}"


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def shorten(text: str, limit: int) -> str:
    if units(text) <= limit:
        return text
    # Не разрываем пару суррогатов у эмодзи на границе строки.
    cut = text.encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore")
    return cut.rstrip() + "…"
