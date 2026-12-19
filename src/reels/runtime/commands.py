"""Команды локального запуска."""

import argparse
import json
import signal
import sqlite3
from uuid import uuid4

from reels.runtime.config import WORKERS, Config, Location, Permissions
from reels.runtime.paths import data_root
from reels.runtime.scheduler import Busy, status, tick
from reels.runtime.supervisor import _interrupt, supervise, worker_loop


def feed_options(command: argparse.ArgumentParser) -> None:
    command.add_argument(
        "--adapt-feed", action="store_true", help="настраивать просмотр ленты по оценкам"
    )
    command.add_argument(
        "--apply-interests",
        action="store_true",
        help="нажимать кнопки интереса в меню Reels по явным оценкам владельца",
    )
    command.add_argument(
        "--reject-mismatches",
        action="store_true",
        help="с --adapt-feed и --apply-interests автоматически отмечать «Не интересно» "
        "в режиме english-innuendo при метке ИИ, речи на другом языке или вердикте Codex «мимо»",
    )


def runtime_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="пройти от вымышленного показа до карточки без сети")
    logins = actions.add_parser(
        "check-logins", help="дважды открыть ленту и проверить вход Codex без анализа"
    )
    logins.add_argument("--chrome", action="store_true", help="использовать профиль Google Chrome")
    init = actions.add_parser("init", help="создать настройки и обновить базу")
    report = actions.add_parser("status", help="состояние процессов, очередь и последние события")
    timer = actions.add_parser("tick", allow_abbrev=False, help="выполнить один проход таймера")
    run = actions.add_parser("run", allow_abbrev=False, help="запустить в терминале до Ctrl+C")
    run.add_argument(
        "--auto-dialogues",
        action="store_true",
        help="проверять через Codex и присылать только новые диалоги из адаптивной ленты",
    )
    worker = actions.add_parser("worker", allow_abbrev=False, help="запустить один процесс")
    worker.add_argument("name", choices=WORKERS)
    worker.add_argument("--once", action="store_true", help="выполнить один проход и выйти")
    for command in (init, report, timer, run, worker):
        command.add_argument("--trial", help="отдельная база и настройки теста")
    for command in (run, timer):
        command.add_argument(
            "--apply-cleanup", action="store_true", help="разрешить удаление файлов"
        )
    for command in (run, worker):
        feed_options(command)
        command.add_argument("--collect", action="store_true", help="разрешить запуск Instagram")
        command.add_argument("--use-codex", action="store_true", help="разрешить вызовы модели")
        command.add_argument("--poll", action="store_true", help="разрешить опрос и ответы бота")
        command.add_argument(
            "--send", action="store_true", help="разрешить отправку очереди в Telegram"
        )


def _execute(args: argparse.Namespace) -> dict[str, object] | None:
    if args.action == "demo":
        from reels.runtime.pilot import demo

        return demo()
    if args.action == "check-logins":
        from reels.runtime.logins import check_logins

        return check_logins(data_root(), chrome=args.chrome)
    loc = Location.current(args.trial, create=args.action == "init")
    if args.action == "init":
        return loc.initialize()
    config = Config.load(loc.config)
    if args.action == "status":
        return status(loc, config)
    permissions = Permissions(
        collect=getattr(args, "collect", False),
        adapt_feed=getattr(args, "adapt_feed", False),
        auto_dialogues=getattr(args, "auto_dialogues", False),
        apply_interests=getattr(args, "apply_interests", False),
        reject_mismatches=getattr(args, "reject_mismatches", False),
        use_codex=getattr(args, "use_codex", False),
        poll=getattr(args, "poll", False),
        send=getattr(args, "send", False),
        apply_cleanup=getattr(args, "apply_cleanup", False),
    )
    if permissions.reject_mismatches and not (
        permissions.collect and permissions.adapt_feed and permissions.apply_interests
    ):
        raise ValueError("Для --reject-mismatches нужны --collect --adapt-feed --apply-interests")
    if permissions.apply_interests and not permissions.adapt_feed:
        raise ValueError("Для --apply-interests требуется --adapt-feed")
    if permissions.auto_dialogues and not (
        permissions.send
        and permissions.use_codex
        and permissions.collect
        and permissions.adapt_feed
    ):
        raise ValueError("Для --auto-dialogues нужны --collect --adapt-feed --use-codex --send")
    if permissions.adapt_feed and (
        not permissions.collect or (args.action == "worker" and args.name != "collector")
    ):
        raise ValueError("--adapt-feed применяется только со сборщиком и --collect")
    if args.action == "tick":
        return tick(loc, config, permissions, uuid4().hex)
    signal.signal(signal.SIGTERM, _interrupt)
    if args.action == "worker":
        if not config.enabled(permissions)[args.name]:
            raise ValueError("Проверьте флаг запуска, лимиты и включение процесса в runtime.toml")
        state = worker_loop(args.name, loc, permissions, uuid4().hex, once=args.once)
        return {"worker": args.name, "state": state}
    supervise(loc, permissions)
    return None


def runtime(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    try:
        report = _execute(args)
        if report is not None:
            print(json.dumps({"mode": "runtime-" + args.action, **report}, ensure_ascii=False))
            if report.get("ok") is False or report.get("state") in (
                "model_required",
                "dependencies_required",
                "binding_required",
                "binding_changed",
                "check_inputs",
                "io_error",
                "database_error",
                "telegram_error",
            ):
                parser.exit(1)
            if report.get("state") in (
                "source_paused",
                "preview_unavailable",
                "manual_pause",
                "storage_or_queue_limit",
                "files_limit",
                "queue_limit",
                "quota_exhausted",
                "login_required",
                "review_required",
                "rate_limited",
                "unknown",
                "failed",
                "busy",
                "daily_limit",
                "telegram_retry",
            ):
                parser.exit(3)
    except Busy:
        parser.exit(3, "Процесс уже запущен.\n")
    except ImportError:
        parser.exit(
            1, "Установите зависимости через uv sync --locked --extra probe --extra media\n"
        )
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Ошибка запуска — {exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Запуск остановлен. Состояние сохранено в локальной базе.\n")
