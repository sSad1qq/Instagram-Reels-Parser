"""Закрытые данные проверки хранятся отдельно от исходного кода."""

import os
import re
import sys
from pathlib import Path

from reels.private import is_link, is_private, private_mkdir


def data_root(*, create: bool = True) -> Path:
    if "REELS_HOME" in os.environ:
        root = Path(os.environ["REELS_HOME"]).expanduser()
    elif os.name == "nt":
        local = os.environ.get("LOCALAPPDATA")
        base = Path(local) if local else Path.home() / "AppData" / "Local"
        root = base / "Instagram-Reels-Parser"
    else:
        folder = "Library/Application Support" if sys.platform == "darwin" else ".local/share"
        root = Path.home() / folder / "instagram-reels-parser"
    if not root.is_absolute():
        raise ValueError("Для REELS_HOME укажите абсолютный путь вне репозитория")
    if os.name == "nt" and any(is_link(p) for p in (root, *root.parents)):
        raise ValueError("Каталог данных не должен проходить через ссылку или точку подключения")
    root = root.resolve()
    if any((p / ".git").exists() for p in (root, *root.parents)):
        raise ValueError("Выберите каталог REELS_HOME вне репозитория")
    if create:
        private_mkdir(root, parents=True, exist_ok=True)
    elif os.name == "nt" and root.exists() and not is_private(root, directory=True):
        raise ValueError("Для данных Reels нужен личный каталог Windows")
    return root


def trial_directory(root: Path, name: str | None, *, create: bool = True) -> Path:
    if name is None:
        return root
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}", name):
        raise ValueError("Для теста укажите короткое имя из латинских букв, цифр, - или _")
    trial = root / "trials" / name
    if is_link(trial.parent) or is_link(trial):
        raise ValueError("Тестовый каталог не должен быть ссылкой")
    if create:
        private_mkdir(trial, parents=True, exist_ok=True)
    return trial
