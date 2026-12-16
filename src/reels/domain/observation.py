"""Контракт одного показа и доступных в этот момент счётчиков."""

from dataclasses import dataclass
from datetime import datetime


def _has_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True, kw_only=True)
class Metric:
    """Видимый счётчик. Исходная надпись сохраняется даже после округления."""

    raw: str
    value: int
    rounded: bool = False

    def __post_init__(self) -> None:
        if not _has_text(self.raw):
            raise ValueError("Для видимого счётчика нужна исходная надпись")
        if type(self.value) is not int or self.value < 0:
            raise ValueError("Значение счётчика должно быть целым и неотрицательным")
        if not isinstance(self.rounded, bool):
            raise ValueError("Признак округления должен быть логическим")


@dataclass(frozen=True, kw_only=True)
class Observation:
    """Один показ с установленным кодом публикации. Скрытые счётчики равны None."""

    session_id: str
    position: int
    observed_at: datetime
    reel_code: str
    source_url: str
    authors: tuple[str, ...] = ()
    views: Metric | None = None
    likes: Metric | None = None
    comments: Metric | None = None
    reposts: Metric | None = None
    shares: Metric | None = None

    @property
    def key(self) -> tuple[str, int]:
        """При повторе ролика меняется ключ показа, код публикации сохраняется."""
        return self.session_id, self.position

    def __post_init__(self) -> None:
        if not _has_text(self.session_id):
            raise ValueError("Нужен идентификатор сеанса")
        if type(self.position) is not int or self.position < 1:
            raise ValueError("Нумерация показов начинается с единицы")
        if not isinstance(self.observed_at, datetime) or self.observed_at.utcoffset() is None:
            raise ValueError("Для времени показа нужен часовой пояс")
        if not _has_text(self.reel_code) or any(char.isspace() for char in self.reel_code):
            raise ValueError("Код публикации не может быть пустым или содержать пробелы")
        if not _has_text(self.source_url):
            raise ValueError("Нужна исходная ссылка на публикацию")
        if not isinstance(self.authors, tuple) or not all(map(_has_text, self.authors)):
            raise ValueError("Ожидается кортеж непустых имён авторов")
        for metric in (self.views, self.likes, self.comments, self.reposts, self.shares):
            if metric is not None and not isinstance(metric, Metric):
                raise ValueError("Счётчик должен быть объектом Metric или отсутствовать")
