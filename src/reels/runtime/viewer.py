"""Локальный каталог Reels. Процесс не запускает сборщик и не читает настройки бота."""

import re
import sqlite3
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from reels.adapters.artifacts import verify_file
from reels.adapters.media.viewer import cover, playable
from reels.adapters.sqlite.database import read_connection, read_database
from reels.adapters.sqlite.viewer import catalog, details, media_file, recipient
from reels.application.collector import MAX_CLIP_BYTES
from reels.application.feedback import RATINGS
from reels.application.media import InvalidCapture
from reels.runtime.paths import data_root, trial_directory

_UI = Path(__file__).with_name("dist")


@contextmanager
def _snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    with read_connection(path) as db:
        db.execute("BEGIN")
        try:
            yield db
        finally:
            db.rollback()


def _video(request: Request, data: bytes, kind: str) -> Response:
    """Браузер запрашивает один диапазон при запуске или перемотке."""
    size = len(data)
    headers = {"Accept-Ranges": "bytes"}
    status = 200
    requested = request.headers.get("range", "")
    match = re.fullmatch(r"bytes=(\d{0,16})-(\d{0,16})", requested)
    if match and any(match.groups()):
        first, last = match.groups()
        start = int(first) if first else max(size - int(last), 0)
        end = min(int(last) + 1, size) if first and last else size
        if start >= end:
            return Response(status_code=416, headers={"Content-Range": f"bytes */{size}"})
        data = data[start:end]
        headers["Content-Range"] = f"bytes {start}-{end - 1}/{size}"
        status = 206
    headers["Content-Length"] = str(len(data))
    return Response(b"" if request.method == "HEAD" else data, status, headers, kind)


def create_app(data: Path, trial: str | None, selected: int | None = None) -> FastAPI:
    path, folder = data / "reels.sqlite3", data / "artifacts"
    with read_database(path) as db:
        recipient(db, selected)
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def local(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        host = request.headers.get("host", "")
        if not re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::[0-9]{1,5})?", host):
            return Response(status_code=403)
        if request.url.path.startswith("/api/") and (
            request.headers.get("sec-fetch-site") not in (None, "none", "same-origin")
            or request.headers.get("origin") not in (None, f"http://{host}")
        ):
            return Response(status_code=403)
        try:
            response = await call_next(request)
        except (sqlite3.Error, ValueError, OSError):
            response = JSONResponse({"detail": "Не удалось прочитать каталог"}, status_code=503)
        response.headers.update(
            {
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                "Cross-Origin-Resource-Policy": "same-origin",
                "Referrer-Policy": "no-referrer",
                "Content-Security-Policy": (
                    "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                    "base-uri 'none'; frame-ancestors 'none'; object-src 'none'; form-action 'none'"
                ),
            }
        )
        return response

    @app.get("/api/catalog")
    def index(request: Request) -> Response:
        with _snapshot(path) as db:
            result = catalog(db, folder, recipient(db, selected))
        result.update(trial=trial, ratings=RATINGS)
        response = JSONResponse(jsonable_encoder(result))
        tag = '"' + sha256(response.body).hexdigest() + '"'
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers={"ETag": tag})
        response.headers["ETag"] = tag
        return response

    @app.get("/api/reels/{code}")
    def reel(code: str) -> dict[str, object]:
        with _snapshot(path) as db:
            info = details(db, code, recipient(db, selected))
        if info is None:
            raise HTTPException(404, "Публикация не найдена")
        return info

    @app.api_route("/api/media/{code}/{number}", methods=["GET", "HEAD"])
    def media(
        request: Request, code: str, number: int, mp4: bool = False, poster: bool = False
    ) -> Response:
        try:
            with _snapshot(path) as db:
                key, item = media_file(db, code, number)
            if not number and item.size > MAX_CLIP_BYTES:
                raise InvalidCapture
            source = verify_file(folder, key, item)
            if number:
                return FileResponse(source, media_type="image/jpeg")
            if poster:
                preview = cover(source, item.checksum)
                return Response(preview, media_type="image/jpeg")
            clip = playable(source, item.checksum, mp4)
        except (ValueError, OSError, InvalidCapture):
            raise HTTPException(404, "Файл недоступен") from None
        return _video(request, clip, "video/mp4" if mp4 else "video/webm")

    if _UI.is_dir():
        app.mount("/", StaticFiles(directory=_UI, html=True))
    return app


def serve(trial: str | None, port: int, selected: int | None) -> None:
    if not 1 <= port <= 65535:
        raise ValueError("Допустимый порт от 1 до 65535")
    if not (_UI / "index.html").is_file():
        raise ValueError(
            "Соберите интерфейс из корня проекта: npm --prefix viewer ci && "
            "npm --prefix viewer run build"
        )
    data = trial_directory(data_root(), trial, create=False)
    app = create_app(data, trial, selected)
    print(f"Каталог Reels — http://127.0.0.1:{port}/  ·  Для остановки нажмите Ctrl+C", flush=True)
    uvicorn.run(app, host="127.0.0.1", port=port, access_log=False, proxy_headers=False)
