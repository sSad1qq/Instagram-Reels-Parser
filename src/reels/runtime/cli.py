"""Автономные команды и явный запуск проверки Instagram."""

import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from datetime import date

from reels.adapters.synthetic import synthetic_observation
from reels.application.collector import CLIP_SECONDS, QUEUE_LIMIT, CollectionPaused, Limits
from reels.application.demo import Settings, run_demo
from reels.application.judge import MODEL
from reels.application.probe import TARGET
from reels.domain.digest import DEFAULT_LIMIT
from reels.runtime.commands import feed_options, runtime, runtime_commands
from reels.runtime.recovery import recovery, recovery_commands


def _number(value: str) -> int:
    number = int(value)
    if not 0 < number < 2**63:
        raise argparse.ArgumentTypeError("Нужен положительный номер записи SQLite")
    return number


def _media_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("download", help="один раз загрузить модель small для распознавания")
    prepare = actions.add_parser("prepare", help="проверить записи и вычислить признаки")
    status = actions.add_parser("status", help="состояние последних захватов без текста реплик")
    inspect = actions.add_parser("inspect", help="показать время кадров и текст реплик одного Reel")
    inspect.add_argument("--show", type=_number, required=True, help="номер показа из media status")
    inspect.add_argument("--trial", help="имя теста, указанное при сборе")
    speech = actions.add_parser("speech", help="распознать речь в выбранных записях")
    speech.add_argument("--show", type=_number, help="выбрать один показ и обработать только его")
    cleanup = actions.add_parser(
        "cleanup", help="проверить, какие записи можно удалить", allow_abbrev=False
    )
    cleanup.add_argument("--apply", action="store_true", help="удалить проверенные файлы")
    for action in (prepare, status, speech, cleanup):
        action.add_argument("--trial", help="имя теста, указанное при сборе")
        action.add_argument("--limit", type=_number, default=50, help="размер партии, обычно 50")


def _preference_commands(parser: argparse.ArgumentParser) -> None:
    from reels.domain.preferences import FOCUSES

    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="показать три решения на вымышленных признаках без сети")
    select = actions.add_parser("select", help="отобрать ролики для разметки или распознавания")
    select.add_argument(
        "--explore", action="store_true", help="дать оценить один непривычный ролик на версию"
    )
    status = actions.add_parser("status", help="показать примеры и решения без личного текста")
    feed = actions.add_parser("feed", help="решения при просмотре ленты и оценки владельца")
    scenes = actions.add_parser("scenes", help="добавить признаки сцен к сохранённым примерам")
    configure = actions.add_parser("configure", help="изменить ориентир и состав примеров")
    configure.add_argument("--focus", choices=FOCUSES)
    toggle = configure.add_mutually_exclusive_group()
    toggle.add_argument("--exclude", type=_number, help="исключить пример по номеру")
    toggle.add_argument("--include", type=_number, help="вернуть пример по номеру")
    for action in (select, status, scenes, configure, feed):
        action.add_argument("--trial", help="имя теста, обязательное при тестовой привязке")
    for action in (select, status, scenes, feed):
        action.add_argument("--limit", type=_number, default=50, help="размер партии, обычно 50")


def _judge_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="проверить три вымышленных ответа без сети")
    status = actions.add_parser("status", help="результаты и пауза без личных текстов")
    status.add_argument("--limit", type=_number, default=50, help="сколько показов вывести")
    inspect = actions.add_parser("inspect", help="показать причину, кадры и цитаты одного решения")
    inspect.add_argument("--show", type=_number, required=True, help="номер исходного показа")
    run = actions.add_parser("run", help="оценить отобранные ролики", allow_abbrev=False)
    run.add_argument(
        "--use-codex",
        action="store_true",
        required=True,
        help="передать кадры и текст в OpenAI через Codex CLI",
    )
    run.add_argument("--resume", action="store_true", help="проверить один ролик после паузы")
    run.add_argument(
        "--retry", action="store_true", help="повтор после исправления ошибки с --show"
    )
    run.add_argument("--model", default=MODEL, help=f"модель Codex, по умолчанию {MODEL}")
    target = run.add_mutually_exclusive_group()
    target.add_argument("--limit", type=_number, default=1, help="размер партии, по умолчанию 1")
    target.add_argument("--show", type=_number, help="только один исходный показ")
    for action in (run, status, inspect):
        action.add_argument("--trial", help="имя теста, обязательное при тестовой привязке")


def _digest_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="отобрать три ролика из четырёх без базы и сети")
    preview = actions.add_parser("preview", help="показать состав без записи в базу")
    build = actions.add_parser("build", help="зафиксировать состав и создать карточки без отправки")
    status = actions.add_parser("status", help="показать сохранённый состав и состояния карточек")
    status.add_argument("--date", type=date.fromisoformat, dest="day", help="дата ГГГГ-ММ-ДД")
    for action in (preview, build, status):
        action.add_argument("--trial", help="имя теста, обязательное при тестовой привязке")
    for action in (preview, build):
        action.add_argument(
            "--limit",
            type=_number,
            default=DEFAULT_LIMIT,
            help=f"максимум карточек, по умолчанию {DEFAULT_LIMIT}",
        )
        action.add_argument("--model", default=MODEL, help="модель уже сохранённых оценок")


def _sender_commands(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("demo", help="воспроизвести потерю ответа без сети и настроек")
    actions.add_parser("list", help="последние 50 подтверждённых показов и состояние карточек")
    enqueue = actions.add_parser("enqueue", help="одобрить один показ без отправки")
    enqueue.add_argument("--show", type=_number, required=True, help="номер показа из sender list")
    enqueue.add_argument("--reason", required=True, help="почему выбран этот Reel")
    preview = actions.add_parser("preview", help="посмотреть сохранённую карточку без сети")
    preview.add_argument("--id", type=_number, required=True, dest="delivery_id")
    actions.add_parser("recover", help="передать прерванные попытки на сверку без сети")
    review = actions.add_parser("review", help="сверить спорные отправки локально")
    review.add_argument("arguments", nargs="*", help="номер из подсказки или sent/retry и ключ")
    run = actions.add_parser(
        "run", help="запустить отправитель для привязанного чата", allow_abbrev=False
    )
    run.add_argument("--trial", help="имя теста, обязательное при тестовой привязке")
    run.add_argument(
        "--send", action="store_true", required=True, help="разрешить реальную отправку"
    )
    target = run.add_mutually_exclusive_group(required=True)
    target.add_argument("--id", type=_number, dest="delivery_id", help="номер одной карточки")
    target.add_argument("--all", action="store_true", dest="all_ready", help="вся готовая очередь")


def _demo() -> None:
    observation = run_demo(synthetic_observation, Settings())
    data = asdict(observation)
    # Сохраняем контракт автономной демонстрации версии 1.
    del data["shares"], data["reposts"]
    data["observed_at"] = observation.observed_at.isoformat()
    result = {"mode": "demo", "schema_version": 1, "observation": data}
    print(json.dumps(result, ensure_ascii=False))


def main() -> None:
    parser = argparse.ArgumentParser(prog="reels", description="Проверка обработки показа Reels")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("demo", help="обработать один вымышленный показ без сети")
    setup = commands.add_parser(
        "setup", help="открыть мастер первоначальной настройки на Mac и Windows", allow_abbrev=False
    )
    setup.add_argument(
        "--check-installation",
        action="store_true",
        help="проверить окружение и совместимость данных без запуска мастера и входа в аккаунты",
    )
    runtime_commands(commands.add_parser("runtime", help="процессы и расписание на Mac и Windows"))
    recovery_commands(commands.add_parser("recovery", help="резервная копия и восстановление"))
    _media_commands(commands.add_parser("media", help="локальная обработка кадров и речи"))
    _preference_commands(commands.add_parser("preferences", help="отбор по оценкам владельца"))
    _judge_commands(commands.add_parser("judge", help="проверка и оценка Reels через Codex"))
    _digest_commands(commands.add_parser("digest", help="подборка Reels за день без отправки"))
    _sender_commands(commands.add_parser("sender", help="карточки Reels и журнал отправок"))
    feedback = commands.add_parser("feedback", help="оценки владельца и ручная проверка")
    forms = feedback.add_subparsers(dest="action", required=True)
    forms.add_parser("demo", help="исправить оценку на временной базе без Telegram")
    mark = forms.add_parser("review", help="предложить показ для оценки через /review reels")
    mark.add_argument("--show", type=_number, required=True, help="номер показа из sender list")
    mark.add_argument("--trial", help="имя теста, обязательное при тестовой привязке")
    viewer = commands.add_parser("viewer", help="открыть локальный каталог Reels для чтения")
    viewer.add_argument("--trial", help="имя теста вместо рабочей базы")
    viewer.add_argument("--port", type=int, default=8765, help="локальный порт, обычно 8765")
    viewer.add_argument("--recipient", type=_number, help="если в базе несколько получателей")
    storage = commands.add_parser("storage", help="локальное хранилище SQLite")
    actions = storage.add_subparsers(dest="action", required=True)
    init = actions.add_parser("init", help="создать или обновить базу в каталоге данных")
    init.add_argument("--trial", help="имя теста вместо рабочей базы")
    actions.add_parser("demo", help="проверить два показа в отдельной временной базе")
    verify = actions.add_parser("verify", help="сверить файлы, показы и задания без браузера")
    verify.add_argument("--trial", help="имя теста вместо рабочей базы")
    jobs = commands.add_parser("jobs", help="очередь заданий SQLite")
    jobs.add_subparsers(dest="action", required=True).add_parser(
        "demo", help="проверить возврат просроченного задания во временной базе"
    )
    control = commands.add_parser("bot", help="управление сбором через Telegram или локально")
    controls = control.add_subparsers(dest="action", required=True)
    controls.add_parser("demo", help="проверить команды на временной базе без сети")
    controls.add_parser("run", help="слушать команды в привязанном личном чате")
    for name, description in (
        ("setup", "привязать чат через скрытый ввод токена"),
        ("status", "показать состояние локально"),
        ("pause", "поставить сбор на ручную паузу локально"),
        ("resume", "снять ручную паузу локально"),
    ):
        controls.add_parser(name, help=description).add_argument(
            "--trial", help="имя теста вместо рабочей базы"
        )
    login = commands.add_parser(
        "login", help="открыть отдельное окно для ручного входа в Instagram"
    )
    run = commands.add_parser("probe", help="проверить реальную ленту в отдельном профиле")
    collector = commands.add_parser(
        "collect", allow_abbrev=False, help="сохранить показы, файлы и задания в SQLite"
    )
    collector.add_argument("--link", help="один Reel по ссылке или - для чтения из stdin")
    collector.add_argument("--trial", help="имя теста с отдельной базой и файлами")
    collector.add_argument("--queue-limit", type=int, default=QUEUE_LIMIT, help="предел очереди")
    collector.add_argument(
        "--clip-seconds",
        type=int,
        default=CLIP_SECONDS,
        help="максимум секунд записи каждого ролика, от 2 до 90",
    )
    collector.add_argument(
        "--feed-only", action="store_true", help="не открывать страницы статистики"
    )
    feed_options(collector)
    collector.add_argument("--resume", action="store_true", help="проверить источник после паузы")
    for action in (login, run, collector):
        action.add_argument(
            "--chrome",
            action="store_true",
            help="использовать отдельный профиль Google Chrome на Mac и Windows",
        )
    for action in (run, collector):
        action.add_argument("--count", type=int, default=1, help=f"число показов от 1 до {TARGET}")
    run.add_argument("--restart", action="store_true", help="проверить вход после перезапуска")
    run.add_argument(
        "--extended",
        action="store_true",
        help="дополнить дату и просмотры со страницы и из профиля",
    )
    check = commands.add_parser("review", help="сверить показы по кадрам без сети")
    check.add_argument("session", help="идентификатор из вывода probe")
    args = parser.parse_args()
    if args.command == "setup":
        if args.check_installation:
            try:
                from reels.runtime.setup_check import check_installation

                check_installation()
            except KeyboardInterrupt:
                parser.exit(130, "Проверка установки отменена.\n")
            except ImportError:
                parser.exit(1, "Не найдены компоненты проверки. Повторите установку Reels.\n")
            except ValueError as exc:
                parser.exit(1, f"Проверка установки Reels не пройдена. {exc}\n")
            print("Установка Reels проверена. Мастер готов к запуску.")
            return

        from reels.runtime.setup_web import serve as serve_setup

        try:
            serve_setup()
        except KeyboardInterrupt:
            parser.exit(130, "Мастер закрыт.\n")
        except (ValueError, sqlite3.Error, OSError) as exc:
            parser.exit(1, f"Не удалось открыть мастер — {exc}\n")
        return
    if args.command == "recovery":
        recovery(args, parser)
        return
    if args.command == "runtime":
        runtime(args, parser)
        return
    if args.command == "demo":
        _demo()
        return
    if args.command == "viewer":
        try:
            from reels.runtime.viewer import serve
        except ImportError:
            parser.exit(1, "Установите каталог через uv sync --locked --extra viewer\n")
        try:
            serve(args.trial, args.port, args.recipient)
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка каталога — {exc}\n")
        return
    if args.command == "media":
        from reels.runtime.media import media

        try:
            media_report = media(
                args.action,
                trial=getattr(args, "trial", None),
                limit=getattr(args, "limit", 1),
                show=getattr(args, "show", None),
                apply=getattr(args, "apply", False),
            )
            print(json.dumps(media_report, ensure_ascii=False))
            if any(
                media_report.get(k)
                for k in ("error", "failed", "needs_capture", "review", "expired")
            ):
                parser.exit(1)
        except ImportError:
            parser.exit(
                1, "Установите зависимости через uv sync --locked --extra probe --extra media\n"
            )
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка обработки медиа — {exc}\n")
        except KeyboardInterrupt:
            parser.exit(
                130, "Обработка остановлена. После истечения срока выдачи повторите запуск.\n"
            )
        return
    if args.command == "judge":
        from reels.runtime.judge import judge

        try:
            judge_report = judge(
                args.action,
                trial=getattr(args, "trial", None),
                limit=getattr(args, "limit", 1),
                show=getattr(args, "show", None),
                resume=getattr(args, "resume", False),
                retry=getattr(args, "retry", False),
                model=getattr(args, "model", MODEL),
                use_codex=getattr(args, "use_codex", False),
            )
            print(json.dumps(judge_report, ensure_ascii=False))
            if args.action == "run":
                if judge_report.get("pause"):
                    parser.exit(3)
                if any(
                    judge_report.get(k)
                    for k in (
                        "invalid",
                        "error",
                        "damaged",
                        "needs_capture",
                        "review",
                        "stale",
                        "expired",
                    )
                ):
                    parser.exit(1)
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка оценки — {exc}\n")
        except KeyboardInterrupt:
            parser.exit(130, "Оценка остановлена. Повторите после истечения срока выдачи.\n")
        return
    if args.command == "preferences":
        from reels.runtime.preferences import preferences

        try:
            preference_report = preferences(
                args.action,
                trial=getattr(args, "trial", None),
                limit=getattr(args, "limit", 50),
                explore=getattr(args, "explore", False),
                focus=getattr(args, "focus", None),
                exclude=getattr(args, "exclude", None),
                include=getattr(args, "include", None),
            )
            print(json.dumps(preference_report, ensure_ascii=False))
            if preference_report.get("failed"):
                parser.exit(1)
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка отбора — {exc}\n")
        except KeyboardInterrupt:
            parser.exit(130, "Отбор остановлен. Команду можно запустить повторно.\n")
        return
    if args.command == "feedback":
        from reels.runtime.feedback import feedback_demo, request_review

        try:
            if args.action == "demo":
                print(json.dumps(feedback_demo(), ensure_ascii=False))
            else:
                request_review(args.show, args.trial)
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка ручной проверки — {exc}\n")
        return
    if args.command == "digest":
        from reels.runtime.digest import digest

        try:
            digest_report = digest(
                args.action,
                trial=getattr(args, "trial", None),
                limit=getattr(args, "limit", DEFAULT_LIMIT),
                model=getattr(args, "model", MODEL),
                day=getattr(args, "day", None),
            )
            print(json.dumps(digest_report, ensure_ascii=False))
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка формирования подборки — {exc}\n")
        except KeyboardInterrupt:
            parser.exit(130, "Сборка остановлена. Повторите команду для того же дня.\n")
        return
    if args.command == "sender":
        from reels.adapters.telegram.api import TelegramError
        from reels.runtime.sender import DeliveryBlocked, sender

        try:
            sender(
                args.action,
                show=getattr(args, "show", None),
                reason=getattr(args, "reason", ""),
                delivery_id=getattr(args, "delivery_id", None),
                arguments=" ".join(getattr(args, "arguments", [])),
                trial=getattr(args, "trial", None),
                send=getattr(args, "send", False),
                all_ready=getattr(args, "all_ready", False),
            )
        except DeliveryBlocked as exc:
            parser.exit(3, f"{exc}\n")
        except (TelegramError, sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка отправителя — {exc}\n")
        except KeyboardInterrupt:
            parser.exit(
                130, "После остановки выполните reels sender recover и reels sender review.\n"
            )
        return
    if args.command == "bot":
        from reels.adapters.telegram.api import TelegramError
        from reels.runtime.bot import bot

        try:
            bot(args.action, getattr(args, "trial", None))
        except (TelegramError, sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка управления — {exc}\n")
        except KeyboardInterrupt:
            parser.exit(130, "Бот остановлен.\n")
        return
    if args.command in ("storage", "jobs"):
        from reels.runtime.jobs import jobs_demo
        from reels.runtime.storage import init_storage, storage_demo, verify_storage

        try:
            if args.command == "jobs":
                result = jobs_demo()
            elif args.action == "verify":
                result = verify_storage(args.trial)
            else:
                result = init_storage(args.trial) if args.action == "init" else storage_demo()
            print(json.dumps(result, ensure_ascii=False))
        except (sqlite3.Error, OSError, ValueError) as exc:
            parser.exit(1, f"Ошибка хранилища — {exc}\n")
        return
    if args.command in ("probe", "collect") and not 1 <= args.count <= TARGET:
        parser.error(f"Укажите от 1 до {TARGET} показов")

    code = None
    if args.command == "collect":
        from reels.adapters.instagram.fields import reel_code

        if args.queue_limit < 1:
            parser.error("Лимит очереди должен быть положительным")
        if not 2 <= args.clip_seconds <= 90:
            parser.error("Укажите от 2 до 90 секунд записи")
        if args.link is not None:
            link = sys.stdin.readline().strip() if args.link == "-" else args.link
            code = reel_code(link)
            if not code or args.count != 1:
                parser.error("Для одной публикации нужны ссылка на Reel и --count 1")

    from reels.runtime.paths import data_root

    try:
        from reels.adapters.instagram.browser import BrowserStopped, chrome_login, manual_login
        from reels.runtime.probe import probe, review
        from reels.runtime.report import Report
    except ModuleNotFoundError as exc:
        if exc.name != "playwright":
            raise
        parser.error("Установите браузерные зависимости через uv sync --locked --extra probe")
    try:
        root = data_root()
        if args.command == "login":
            if args.chrome:
                chrome_login(root / "chrome")
            else:
                manual_login(root / "chromium")
        elif args.command == "collect":
            from reels.runtime.collector import collect

            collect(
                root,
                args.count,
                chrome=args.chrome,
                code=code,
                extended=not args.feed_only,
                seconds=args.clip_seconds,
                limits=Limits(args.queue_limit),
                trial=args.trial,
                resume=args.resume,
                adapt_feed=args.adapt_feed,
                apply_interests=args.apply_interests,
                reject_mismatches=args.reject_mismatches,
            )
        elif args.command == "probe":
            probe(
                root,
                args.count,
                args.restart or args.count == TARGET,
                chrome=args.chrome,
                extended=args.extended,
            )
        else:
            report = Report.load(root, args.session)
            review(report)
            print((report.folder / "report.json").read_text(encoding="utf-8"))
            stats = report.folder / "statistics.json"
            if stats.is_file():
                print(f"Статистика по позициям — {stats}")
    except CollectionPaused as exc:
        parser.exit(3, f"Сбор приостановлен — {exc}\n")
    except (BrowserStopped, OSError, ValueError, sqlite3.Error) as exc:
        parser.exit(1, f"{exc}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Проверка остановлена.\n")
