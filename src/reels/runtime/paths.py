"""Закрытые данные проверки хранятся отдельно от исходного кода."""

import os
import re
import sys
from pathlib import Path


def data_root(*, create: bool = True) -> Path:
    base = Path.home() / (
        "Library/Application Support" if sys.platform == "darwin" else ".local/share"
    )
    root = Path(os.environ.get("REELS_HOME", base / "instagram-reels-parser")).expanduser()
    if not root.is_absolute():
        raise ValueError("Для REELS_HOME укажите абсолютный путь вне репозитория")
    root = root.resolve()
    if any((p / ".git").exists() for p in (root, *root.parents)):
        raise ValueError("Выберите каталог REELS_HOME вне репозитория")
    if create:
        root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return root


def trial_directory(root: Path, name: str | None, *, create: bool = True) -> Path:
    if name is None:
        return root
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name):
        raise ValueError("Для теста укажите короткое имя из латинских букв, цифр, - или _")
    trial = root / "trials" / name
    if trial.parent.is_symlink() or trial.is_symlink():
        raise ValueError("Тестовый каталог не должен быть ссылкой")
    if create:
        trial.mkdir(mode=0o700, parents=True, exist_ok=True)
    return trial
