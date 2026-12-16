"""Правила записи показа независимо от способа хранения."""

from dataclasses import replace
from typing import Literal

from reels.application.probe import Sample

SaveResult = Literal["new_reel", "new_show", "skipped", "supplemented", "unchanged"]


def validate_sample(session_id: str, sample: Sample) -> None:
    if not session_id.strip() or type(sample.position) is not int or sample.position < 1:
        raise ValueError("Для показа нужны сеанс и положительный номер позиции")
    obs = sample.observation
    extra = sample.details
    if obs is None:
        if not sample.reason or not sample.reason.strip():
            raise ValueError("Укажите причину пропуска")
        if sample.caption is not None or sample.published_at is not None or extra is not None:
            raise ValueError("Нельзя привязать данные публикации к пропуску")
        return
    if obs.key != (session_id, sample.position) or sample.reason is not None:
        raise ValueError("Нарушена привязка показа к позиции сеанса")
    if extra is None:
        return
    for checked_at in (extra.views_checked_at, extra.post_checked_at):
        if checked_at is not None and checked_at.utcoffset() is None:
            raise ValueError("Для времени дополнительной проверки нужен часовой пояс")
    if extra.profile_views is not None and (not extra.views_checked_at or extra.views_reason):
        raise ValueError("Для просмотров из профиля нужен замер без причины пропуска")
    if extra.post_time is not None and (not extra.post_checked_at or extra.post_reason):
        raise ValueError("Для даты со страницы нужна проверка без причины пропуска")
    if extra.author_index is not None and not 0 <= extra.author_index < len(obs.authors):
        raise ValueError("Профиль не относится к авторам показа")


def needs_supplement(saved: Sample, incoming: Sample) -> bool:
    """Разрешаем дописать результат проверки, сохраняя исходную карточку."""
    if replace(saved, details=None) != replace(incoming, details=None):
        raise ValueError("Под этим номером уже сохранён другой показ")
    if incoming.details is None or incoming.details == saved.details:
        return False
    if saved.details is not None:
        raise ValueError("У показа уже есть другой результат дополнительной проверки")
    return True
