"""Предварительная проверка установки. Ничего не создаём и не запускаем."""

import platform
import sys
from contextlib import redirect_stderr, redirect_stdout
from importlib import import_module
from importlib.resources import files
from io import StringIO

from reels.runtime.config import Location
from reels.runtime.paths import data_root, trial_directory


def check_installation() -> None:
    # Не передаём установщику диагностику библиотек, локальные пути и содержимое файлов.
    reason = "Не удалось загрузить мастер настройки. Повторите установку."
    try:
        with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
            from reels.adapters.sqlite.database import _MIGRATIONS
            from reels.runtime.setup_config import _trial, check_database
            from reels.runtime.setup_web import _ASSETS, Wizard

            package = files("reels.runtime")
            resources = [package.joinpath("setup_ui", name) for name, _ in _ASSETS.values()]
            resources.append(package.joinpath("runtime.toml"))
            resources.extend(files("reels.adapters.sqlite").joinpath(name) for name in _MIGRATIONS)
            if not all(path.read_text(encoding="utf-8").strip() for path in resources):
                raise ValueError

            reason = "Не удалось загрузить сборщик Instagram. Проверьте установку Playwright."
            import_module("reels.adapters.instagram.collector")
            reason = "Не удалось загрузить библиотеки обработки видео. Повторите установку."
            import_module("reels.adapters.media.features")
            if sys.platform == "win32" or (
                sys.platform == "darwin" and platform.machine() == "arm64"
            ):
                reason = "Не удалось загрузить библиотеки распознавания речи. Повторите установку."
                if sys.platform == "win32":
                    reason = (
                        "Не удалось загрузить распознавание речи. Проверьте Microsoft Visual C++ "
                        "Redistributable x64 (https://aka.ms/vs/17/release/vc_redist.x64.exe). "
                        "После установки откройте Reels повторно."
                    )
                import_module("reels.adapters.media.speech")
            if sys.platform == "win32":
                reason = "Не загружены компоненты Windows для управления процессами."
                for module in ("win32api", "win32job", "win32event", "win32con"):
                    import_module(module)

            reason = "Проверьте доступ к каталогу данных и файлу привязки Telegram."
            root = data_root(create=False)
            if root.exists() and not root.is_dir():
                raise ValueError
            loc = Location(root, _trial(root))
            trial_directory(root, loc.trial, create=False)
            reason = "Проверьте формат и права доступа к настройкам расписания."
            Wizard(loc).config.validate()
            reason = "Локальная база недоступна, несовместима или ожидает сверки восстановления."
            check_database(loc)
    except Exception:
        raise ValueError(reason) from None
