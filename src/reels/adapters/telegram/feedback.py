"""Короткие ключи кнопок и разбор личных примеров без параметров ссылки."""

import re
import unicodedata

from reels.adapters.instagram.fields import reel_code, reel_url
from reels.application.feedback import CUSTOM_REASON, RATINGS, REASONS, Card, Choice, Request


def example(text: str, *, explicit: bool) -> Request | None:
    if not explicit and not text.lower().startswith(("https://", "http://")):
        return None
    parts = text.split(maxsplit=1)
    if not parts or not parts[0].lower().startswith("https://"):
        return Request("help")
    code = reel_code(parts[0])
    if not code or len(code) > 128 or any(ord(c) < 32 for c in parts[0]):
        return Request("help")
    note = None
    if len(parts) == 2:
        note = " ".join(parts[1].split())
        if (
            not explicit
            or len(note) > 300
            or "://" in note
            or any(unicodedata.category(c) in ("Cc", "Cs", "Cf") for c in note)
        ):
            return Request("help")
    return Request("example", code=code, note=note)


def review_request(arguments: str) -> Request | None:
    parts = arguments.split()
    if parts == ["feed"]:
        return Request("feed")
    if not parts or parts[0] not in ("reels", "history"):
        return None
    if any(not re.fullmatch(r"[1-9][0-9]{0,17}", p) for p in parts[1:]):
        return Request("help")
    if parts[0] == "reels" and len(parts) <= 2:
        return Request("reels", cursor=int(parts[1]) if len(parts) == 2 else 0)
    if parts[0] == "history" and 2 <= len(parts) <= 3:
        return Request(
            "history", item_id=int(parts[1]), cursor=int(parts[2]) if len(parts) == 3 else 0
        )
    return Request("help")


def parse_choice(data: str) -> Choice | None:
    match = re.fullmatch(r"f:([0-9a-f]{20}):([a-z]+)(?::([1-9][0-9]{0,18}))?", data)
    if match:
        key, action, revision = match.groups()
        if not revision and (action in RATINGS or action in ("history", "skip")):
            return Choice(key, action)
        if revision and (action in REASONS or action == "custom") and int(revision) < 2**63:
            return Choice(key, action, int(revision))
    return None


def keyboard(card: Card) -> dict[str, list[list[dict[str, str]]]]:
    def button(action: str, text: str, selected: bool, suffix: str = "") -> dict[str, str]:
        return {
            "text": ("✓ " if selected else "") + text,
            "callback_data": f"f:{card.key}:{action}{suffix}",
        }

    rows = [
        [{"text": "Открыть Reel", "url": reel_url(card.code)}],
        [button(k, text, k == card.rating) for k, text in RATINGS.items()],
    ]
    if card.rating == "no":
        options = [
            button(k, text, k == card.reason, f":{card.revision}") for k, text in REASONS.items()
        ]
        rows.extend((options[:2], options[2:]))
        rows.append([button("custom", CUSTOM_REASON, card.reason == "custom", f":{card.revision}")])
    elif card.in_review:
        rows.append([button("skip", "Пропустить", False)])
    if card.rating:
        rows.append([button("history", "История оценок", False)])
    return {"inline_keyboard": rows}
