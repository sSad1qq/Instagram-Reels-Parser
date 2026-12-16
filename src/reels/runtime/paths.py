"""Закрытые данные проверки хранятся отдельно от исходного кода."""

import os
import sys
from pathlib import Path


def data_root() -> Path:
    base = Path.home() / (
        "Library/Application Support" if sys.platform == "darwin" else ".local/share"
    )
    root = Path(os.environ.get("REELS_HOME", base / "instagram-reels-parser")).expanduser()
    if not root.is_absolute():
        raise ValueError("Для REELS_HOME укажите абсолютный путь вне репозитория")
    root = root.resolve()
    if any((p / ".git").exists() for p in (root, *root.parents)):
        raise ValueError("Выберите каталог REELS_HOME вне репозитория")
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    return root
