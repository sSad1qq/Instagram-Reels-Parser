"""Ограниченный досмотр того же ролика без управления плеером."""

from math import isfinite
from time import monotonic

from playwright.sync_api import Page

from reels.adapters.instagram.feed import Snapshot, read
from reels.application.probe import rejection
from reels.domain.feed import Tail


def watch_tail(page: Page, snap: Snapshot, *, max_seconds: float) -> tuple[Tail, int]:
    """Возвращает причину остановки и время наблюдения после захвата в миллисекундах."""
    source = snap.data.get("sourceId")
    if not source or not isfinite(max_seconds):
        return "unavailable", 0
    if max_seconds <= 0:
        return "limit", 0

    start = moved = monotonic()
    status: Tail
    previous = None  # Запись до досмотра могла начать отсчёт с нуля.
    while True:
        current = read(page)
        if (
            isinstance(current, str)
            or rejection(snap.card, current.card)
            or current.card.ai_label
            or current.data.get("sourceId") != source
        ):
            status = "changed"
            break
        data = current.data
        duration, clock, rate = data.get("duration"), data["clock"], data["rate"]
        if not duration or not isfinite(duration) or duration < 0:
            status = "unavailable"
            break
        # playedTo учитывает и конец, пройденный за время сохранения записи.
        if max(clock, data["playedTo"]) >= duration - 0.1:
            status = "end"
            break
        if previous is not None and clock < previous:
            # Перемотку назад в середине не считаем досмотром.
            status = "end" if previous >= duration - 0.5 and clock < 0.5 else "changed"
            break
        now = monotonic()
        if previous is None or clock > previous:
            moved = now
        if not data["ready"] or rate <= 0 or now - moved >= 1:
            status = "stalled"
            break
        remaining = max_seconds - (now - start)
        if remaining <= 0:
            status = "limit"
            break
        previous = clock
        page.wait_for_timeout(1000 * min(remaining, 0.25, (duration - clock - 0.05) / rate))
    return status, round((monotonic() - start) * 1000)
