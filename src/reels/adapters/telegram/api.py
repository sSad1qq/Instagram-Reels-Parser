"""HTTPS без перенаправлений. Путь запроса содержит токен и не попадает в ошибки."""

import json
import re
import ssl
import sys
from contextlib import closing
from dataclasses import dataclass, field
from http.client import HTTPException, HTTPSConnection
from pathlib import Path

from reels.adapters.telegram.feedback import example, keyboard, review_request
from reels.application.control import Command
from reels.application.feedback import Card, Request
from reels.application.outbox import Review, parse_review


class TelegramError(Exception):
    """Безопасное сообщение об отказе Bot API."""


class TemporaryError(TelegramError):
    def __init__(self, retry_after: int = 0):
        self.retry_after = retry_after
        super().__init__("Telegram временно недоступен")


@dataclass(frozen=True)
class Callback:
    query_id: str = field(repr=False)
    bot_id: int
    message_id: int
    data: str = field(repr=False)
    markup: object = field(default=None, repr=False)


@dataclass(frozen=True)
class Update:
    number: int
    sender: int | None = None
    text: str = field(default="", repr=False)
    callback: Callback | None = None

    def command(self, owner: int, username: str) -> Command | Review | Request | None:
        if self.sender != owner:
            return None
        text = self.text.strip()
        if not text.startswith("/"):
            return example(text, explicit=False)
        command, _, arguments = text.partition(" ")
        name, at, target = command.partition("@")
        if at and target.lower() != username.lower():
            return None
        if name == "/review":
            return review_request(arguments) or parse_review(arguments)
        if name == "/example":
            return example(arguments, explicit=True)
        if arguments:
            return None
        match name:
            case "/pause":
                return "pause"
            case "/resume":
                return "resume"
            case "/status":
                return "status"
            case "/help" | "/start":
                return "help"
        return None


def _update(item: object) -> Update:
    if not isinstance(item, dict):
        raise TelegramError("Некорректное событие Telegram")
    number = item.get("update_id")
    if type(number) is not int or not 0 <= number < 2**63 - 1:
        raise TelegramError("Некорректный номер события Telegram")
    query = item.get("callback_query")
    if query is not None and (not isinstance(query, dict) or "message" in item):
        return Update(number)
    msg = query.get("message") if query is not None else item.get("message")
    if not isinstance(msg, dict) or any(
        key in msg for key in ("forward_origin", "forward_date", "via_bot", "sender_chat")
    ):
        return Update(number)
    chat, text = msg.get("chat"), msg.get("text")
    author = (query if query is not None else msg).get("from")
    if (
        isinstance(chat, dict)
        and chat.get("type") == "private"
        and type(chat.get("id")) is int
        and isinstance(author, dict)
        and author.get("is_bot") is False
        and type(author.get("id")) is int
        and 0 < author["id"] == chat["id"] < 2**63
    ):
        if query is None:
            return Update(number, author["id"], text) if isinstance(text, str) else Update(number)
        source, message_id = msg.get("from"), msg.get("message_id")
        query_id, data = query.get("id"), query.get("data")
        if (
            isinstance(source, dict)
            and source.get("is_bot") is True
            and type(source.get("id")) is int
            and 0 < source["id"] < 2**63
            and type(message_id) is int
            and 0 < message_id < 2**63
            and msg.get("date") != 0
            and isinstance(query_id, str)
            and 0 < len(query_id) <= 256
            and isinstance(data, str)
            and "game_short_name" not in query
        ):
            callback = Callback(query_id, source["id"], message_id, data, msg.get("reply_markup"))
            return Update(number, author["id"], callback=callback)
    return Update(number)


def _tls_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    # Python с python.org на Mac может не иметь своего набора корневых сертификатов.
    if sys.platform == "darwin" and not ctx.cert_store_stats()["x509_ca"]:
        bundle = Path("/etc/ssl/cert.pem")
        if bundle.is_file():
            ctx.load_verify_locations(cafile=bundle)
    return ctx


class Telegram:
    def __init__(self, token: str):
        if not re.fullmatch(r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]{20,128}", token):
            raise TelegramError("Проверьте формат токена BotFather")
        self._token = token
        self._context = _tls_context()

    @property
    def bot_id(self) -> int:
        return int(self._token.partition(":")[0])

    def _post(self, method: str, data: dict[str, object], timeout: int = 15) -> object:
        try:
            with closing(
                HTTPSConnection("api.telegram.org", timeout=timeout, context=self._context)
            ) as connection:
                connection.request(
                    "POST",
                    f"/bot{self._token}/{method}",
                    json.dumps(data).encode(),
                    {"Content-Type": "application/json"},
                )
                with connection.getresponse() as response:
                    status = response.status
                    content = response.read(4_000_001)
        except ssl.SSLCertVerificationError:
            raise TelegramError("Не удалось проверить сертификат Telegram") from None
        except (OSError, HTTPException):
            raise TemporaryError() from None
        if status >= 500 or len(content) > 4_000_000:
            raise TemporaryError()
        try:
            result = json.loads(content)
        except (ValueError, RecursionError):
            raise TemporaryError() from None
        if not isinstance(result, dict):
            raise TemporaryError()
        if (
            status == 200
            and result.get("ok") is True
            and "result" in result
            and "error_code" not in result
        ):
            return result["result"]
        # Несогласованный ответ нельзя принимать за доказательство отказа в доставке.
        code = result.get("error_code")
        if (
            result.get("ok") is not False
            or "result" in result
            or type(code) is not int
            or code != status
            or not 400 <= status < 500
            or status == 408
        ):
            raise TemporaryError()
        if code == 429:
            params = result.get("parameters")
            wait = params.get("retry_after") if isinstance(params, dict) else None
            if wait is not None and (type(wait) is not int or not 0 < wait <= 2**31 - 1):
                raise TemporaryError()
            raise TemporaryError(wait or 5)
        if code == 409:
            raise TelegramError("Остановите другой опрос этого бота или проверьте webhook")
        if code in (401, 404):
            raise TelegramError("Telegram отклонил токен. Повторите настройку бота")
        raise TelegramError("Telegram отклонил запрос")

    def identity(self) -> tuple[int, str]:
        result = self._post("getMe", {})
        if (
            isinstance(result, dict)
            and result.get("is_bot") is True
            and type(result.get("id")) is int
            and str(result["id"]) == self._token.partition(":")[0]
            and isinstance(result.get("username"), str)
            and re.fullmatch(r"[a-zA-Z0-9_]{1,64}", result["username"])
        ):
            return result["id"], result["username"]
        raise TelegramError("Не удалось подтвердить бота")

    def updates(self, offset: int, timeout: int = 25) -> list[Update]:
        result = self._post(
            "getUpdates",
            {
                "offset": offset,
                "timeout": timeout,
                "limit": 20,
                "allowed_updates": ["message", "callback_query"],
            },
            timeout + 10,
        )
        if not isinstance(result, list):
            raise TemporaryError()
        return sorted((_update(item) for item in result), key=lambda update: update.number)

    def answer(self, query_id: str, text: str, *, alert: bool) -> None:
        result = self._post(
            "answerCallbackQuery",
            {
                "callback_query_id": query_id,
                "text": text[:200],
                "show_alert": alert,
            },
        )
        if result is not True:
            raise TemporaryError()

    def edit(self, owner: int, message_id: int, card: Card) -> None:
        result = self._post(
            "editMessageReplyMarkup",
            {
                "chat_id": owner,
                "message_id": message_id,
                "reply_markup": keyboard(card),
            },
        )
        if self._receipt(result, owner) != message_id:
            raise TemporaryError()

    def send(self, owner: int, text: str, *, card: Card | None = None) -> int:
        data: dict[str, object] = {"chat_id": owner, "text": text}
        if card is not None:
            data["link_preview_options"] = {"is_disabled": True}
            data["reply_markup"] = keyboard(card)
        return self._receipt(self._post("sendMessage", data), owner)

    @staticmethod
    def _receipt(result: object, owner: int) -> int:
        if not isinstance(result, dict):
            raise TemporaryError()
        number = result.get("message_id")
        chat = result.get("chat")
        if (
            type(number) is not int
            or not 0 < number < 2**63
            or not isinstance(chat, dict)
            or chat.get("type") != "private"
            or type(chat.get("id")) is not int
            or chat["id"] != owner
        ):
            raise TemporaryError()
        return number
