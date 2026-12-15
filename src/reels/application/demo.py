"""Проверка одного показа при отключённых внешних действиях."""

from collections.abc import Callable
from dataclasses import dataclass

from reels.domain.observation import Observation


@dataclass(frozen=True, kw_only=True)
class Settings:
    collection_enabled: bool = False
    judging_enabled: bool = False
    delivery_enabled: bool = False


def run_demo(source: Callable[[], Observation], settings: Settings) -> Observation:
    if settings.collection_enabled or settings.judging_enabled or settings.delivery_enabled:
        raise ValueError("Для демонстрации отключите сбор, оценку и отправку")
    return source()
