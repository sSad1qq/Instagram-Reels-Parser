"""HTTPS без перенаправлений. Путь запроса содержит токен и не попадает в ошибки."""

import json
import re
import secrets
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
from reels.application.text import shorten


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
    reply_to: tuple[int, int] | None = None  # бот и номер его сообщения в этом же чате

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


def _reply_to(message: object, owner: int) -> tuple[int, int] | None:
    if not isinstance(message, dict) or any(
        name in message for name in ("forward_origin", "forward_date", "via_bot", "sender_chat")
    ):
        return None
    chat, source, mid = message.get("chat"), message.get("from"), message.get("message_id")
    if (
        isinstance(chat, dict)
        and chat.get("type") == "private"
        and type(chat.get("id")) is int
        and chat["id"] == owner
        and isinstance(source, dict)
        and source.get("is_bot") is True
        and type(source.get("id")) is int
        and 0 < source["id"] < 2**63
        and type(mid) is int
        and 0 < mid < 2**63
        and message.get("date") != 0
    ):
        return source["id"], mid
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
            if not isinstance(text, str):
                return Update(number)
            reply_to = _reply_to(msg.get("reply_to_message"), author["id"])
            return Update(number, author["id"], text, reply_to=reply_to)
        target = _reply_to(msg, author["id"])
        query_id, data = query.get("id"), query.get("data")
        if (
            target is not None
            and isinstance(query_id, str)
            and 0 < len(query_id) <= 256
            and isinstance(data, str)
            and "game_short_name" not in query
        ):
            callback = Callback(query_id, *target, data, msg.get("reply_markup"))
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


def _body(data: dict[str, object]) -> tuple[bytes, str]:
    video = data.get("video")
    if not isinstance(video, bytes):
        return json.dumps(data).encode(), "application/json"
    boundary = "reels-" + secrets.token_hex(20)
    parts = []
    for name, value in data.items():
        if name == "video":
            continue
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        header = f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"'
        parts.append(f"{header}\r\n\r\n{text}\r\n".encode())
    parts.append(
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="video"; filename="reel.mp4"'
            "\r\nContent-Type: video/mp4\r\n\r\n"
        ).encode()
    )
    parts.extend((video, f"\r\n--{boundary}--\r\n".encode()))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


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
        body, content_type = _body(data)
        try:
            with closing(
                HTTPSConnection("api.telegram.org", timeout=timeout, context=self._context)
            ) as connection:
                connection.request(
                    "POST",
                    f"/bot{self._token}/{method}",
                    body,
                    {"Content-Type": content_type},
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
                "text": shorten(text, 200),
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

    def ask_reason(self, owner: int, message_id: int, text: str) -> int:
        data: dict[str, object] = {
            "chat_id": owner,
            "text": text,
            "reply_parameters": {"message_id": message_id},
            "reply_markup": {"force_reply": True, "input_field_placeholder": "Напиши свою причину"},
        }
        return self._receipt(self._post("sendMessage", data), owner)

    def send_video(self, owner: int, caption: str, card: Card, video: bytes) -> int:
        data: dict[str, object] = {
            "chat_id": owner,
            "video": video,
            "caption": caption,
            "supports_streaming": True,
            "reply_markup": keyboard(card),
        }
        return self._receipt(self._post("sendVideo", data, 90), owner)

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
