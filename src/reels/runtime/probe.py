"""Запуск ограниченного сеанса и независимая сверка его результатов."""

import json
from pathlib import Path

from reels.adapters.instagram.browser import FEED, BrowserStopped, chromium, open_page
from reels.adapters.instagram.details import collect_details
from reels.adapters.instagram.feed import capture, next_card, wait_card
from reels.runtime.report import Report


def probe(
    root: Path, count: int, restart: bool, *, chrome: bool = False, extended: bool = False
) -> None:
    report = Report.create(root)
    profile = root / ("chrome" if chrome else "chromium")
    print(f"Сеанс {report.folder.name}", flush=True)
    try:
        with chromium(profile, chrome=chrome) as context:
            page = open_page(context, FEED)
            snap = wait_card(page)
            extra = None
            for position in range(1, count + 1):
                if position > 1:
                    if extra:
                        page.bring_to_front()
                    snap = next_card(page, snap.card)
                sample, frames = capture(page, report.folder.name, position, snap)
                report.append(sample, frames)
                progress = sample.reason or "ожидает сверки"
                if extended and sample.observation:
                    extra = extra or context.new_page()
                    extra.bring_to_front()
                    details, evidence = collect_details(extra, sample)
                    report.supplement(sample, details, evidence)
                    progress = (
                        f"дата — {details.post_reason or 'есть'}, "
                        f"просмотры — {details.views_reason or 'есть'}"
                    )
                print(f"{position}/{count} — {progress}", flush=True)
        if restart:
            print("Повторный запуск браузера с тем же профилем", flush=True)
            report.restart = False
            with chromium(profile, chrome=chrome) as context:
                page = open_page(context, FEED)
                snap = wait_card(page)
                report.restart = bool(snap.card.code and snap.card.authors and snap.data["ready"])
        report.status = "завершено"
    except BrowserStopped as exc:
        report.status = str(exc)
        raise
    except (KeyboardInterrupt, OSError):
        report.status = "прервано"
        raise
    finally:
        result = report.save()
        print(json.dumps(result, ensure_ascii=False))
        print(f"Отчёт — {report.folder / 'report.json'}")
        if result["unreviewed"]:
            print(f"Для сверки запустите reels review {report.folder.name}")
        else:
            report.purge()


def review(report: Report) -> None:
    from reels.adapters.instagram.review import review_sample, viewer
    from reels.application.probe import FRAME_COUNT

    with viewer() as page:
        for row in report.samples:
            if not row.observation or row.position in report.verdicts:
                continue
            frames = [
                (report.private / f"{row.position:02}-{i}.jpg").read_bytes()
                for i in range(FRAME_COUNT)
            ]
            evidence = {}
            for name in ("date", "views"):
                image = report.private / f"{row.position:02}-{name}.jpg"
                if image.is_file():
                    evidence[name] = image.read_bytes()
            choice = review_sample(page, row, frames, len(report.samples), evidence)
            if choice is None:
                return
            report.verdicts[row.position] = choice
            report.save()
    report.purge()
