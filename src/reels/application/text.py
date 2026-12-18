"""Размер текста в сообщениях и всплывающих ответах Telegram."""


def units(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def shorten(text: str, limit: int) -> str:
    if units(text) <= limit:
        return text
    # Не разрываем пару суррогатов у эмодзи на границе строки.
    cut = text.encode("utf-16-le")[: (limit - 1) * 2].decode("utf-16-le", errors="ignore")
    return cut.rstrip() + "…"
