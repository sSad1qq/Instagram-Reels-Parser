"""Одна видеокарточка или карточка со ссылкой, если нет пригодной записи."""

import sqlite3
from pathlib import Path

from reels.adapters.artifacts import verify_file
from reels.adapters.sqlite.collector import manifest
from reels.adapters.telegram.api import Telegram
from reels.application.collector import MAX_CLIP_BYTES
from reels.application.feedback import Card
from reels.application.media import InvalidCapture
from reels.application.text import shorten, units


def video_for_card(db: sqlite3.Connection, folder: Path, code: str) -> bytes | None:
    row = db.execute("SELECT id FROM captures WHERE reel_code = ?", (code,)).fetchone()
    if not row:
        return None
    try:
        capture, files = manifest(db, row[0])
        if capture["files_state"] not in (None, "ready") or capture["reel_code"] != code:
            return None
        clip = files[0]
        if clip.number != 0 or clip.size > MAX_CLIP_BYTES:
            return None
        source = verify_file(folder, row[0], clip)
        from reels.adapters.media.telegram import mp4

        return mp4(source)
    except (ImportError, InvalidCapture, OSError, ValueError):
        # Решение о видеозаписи принимаем до первого сетевого запроса.
        return None


def video_caption(text: str) -> str:
    suffix = "\n\nФрагмент из записи ленты"
    budget = 1024 - units(suffix)
    # Объяснение отбора в конце карточки важнее длинной подписи автора.
    body, separator, reason = text.rpartition("\n\nПочему выбран\n")
    if separator:
        tail = separator + shorten(reason, 600)
        return shorten(body, budget - units(tail)) + tail + suffix
    return shorten(text, budget) + suffix


def send_card_message(api: Telegram, owner: int, text: str, card: Card, video: bytes | None) -> int:
    if video is not None:
        return api.send_video(owner, video_caption(text), card, video)
    return api.send(owner, text, card=card)
