"""Разбор видимых надписей Instagram. Не подставляем ноль вместо пропуска."""

import re
from decimal import Decimal
from urllib.parse import urljoin, urlsplit

from reels.domain.observation import Metric

HOSTS = {"www.instagram.com", "instagram.com"}
_REEL = re.compile(r"/(?:[A-Za-z0-9._]{1,30}/)?reels?/([A-Za-z0-9_-]+)/?")
_SCALE = {"k": 3, "тыс": 3, "m": 6, "млн": 6, "b": 9, "млрд": 9}


def reel_code(href: str) -> str | None:
    if not href or "\\" in href or any(c.isspace() for c in href):
        return None
    if href.startswith("/") and not href.startswith("//"):
        href = urljoin("https://www.instagram.com", href)
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    if parts.scheme != "https" or parts.netloc not in HOSTS:
        return None
    match = _REEL.fullmatch(parts.path)
    if not match or match[1].lower() in {"audio", "create", "templates"}:
        return None
    return match[1]


def reel_url(code: str) -> str:
    # Не переносим параметры исходной ссылки, например данные о том, кто поделился Reel.
    url = f"https://www.instagram.com/reel/{code}/"
    if len(code) > 128 or reel_code(url) != code:
        raise ValueError("Недопустимый код Reel")
    return url


def parse_metric(text: str | None) -> Metric | None:
    if not text:
        return None
    raw = text.strip()
    value = " ".join(raw.casefold().split())
    if len(value) > 40:
        return None
    scaled = re.fullmatch(r"([0-9]+(?:[.,][0-9]{1,3})?) ?(k|m|b|тыс|млн|млрд)\.?", value)
    if scaled:
        number = Decimal(scaled[1].replace(",", ".")) * 10 ** _SCALE[scaled[2]]
        return Metric(raw=raw, value=int(number), rounded=True)
    if re.fullmatch(r"[0-9]+|[0-9]{1,3}([ ,.])[0-9]{3}(?:\1[0-9]{3})*", value):
        return Metric(raw=raw, value=int(re.sub("[ ,.]", "", value)))
    return None
