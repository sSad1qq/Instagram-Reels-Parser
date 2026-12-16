"""Локальное окно сверки без доступа к сети и к профилю Instagram."""

from base64 import b64encode
from collections.abc import Iterator
from contextlib import contextmanager
from html import escape

from playwright.sync_api import Error, Page, sync_playwright

from reels.adapters.instagram.browser import BrowserStopped
from reels.application.probe import Sample, Verdict
from reels.domain.observation import Metric


def _counter(metric: Metric | None, percentage: float | None = None) -> str:
    if not metric:
        return "нет данных"
    text = escape(metric.raw)
    if percentage is not None:
        text += f" <small>({percentage:.4g} %)</small>"
    return text


def _page(
    sample: Sample, frames: list[bytes], size: int, evidence: dict[str, bytes] | None = None
) -> str:
    obs = sample.observation
    assert obs
    stats = sample.statistics
    pct = stats.percentages
    date = escape(stats.published_at or "Дата неизвестна")
    views = _counter(stats.views)
    if sample.details:
        if sample.details.post_reason:
            date += f" · {escape(sample.details.post_reason)}"
        if sample.details.views_reason:
            views += f" · {escape(sample.details.views_reason)}"
    if stats.views_per_hour is not None:
        views += f" · в среднем {stats.views_per_hour:.4g} в час"
    snippets = "".join(
        f"<figure><figcaption>{label}</figcaption>"
        f'<img alt="{label}" src="data:image/jpeg;base64,{b64encode(evidence[key]).decode()}">'
        "</figure>"
        for key, label in (("date", "Страница публикации"), ("views", "Профиль автора"))
        if evidence and key in evidence
    )
    images = "".join(
        f'<img alt="Кадр {i}" src="data:image/jpeg;base64,{b64encode(frame).decode()}">'
        for i, frame in enumerate(frames, 1)
    )
    return f"""<!doctype html><html lang="ru"><meta charset="utf-8">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:;
        style-src 'unsafe-inline'">
    <title>Сверка показа {obs.position}</title>
    <style>
    * {{box-sizing:border-box}}
    body {{margin:0; background:#f7f6f1; color:#20201c; font:16px/1.45 system-ui}}
    main {{display:grid; grid-template-columns:52% 1fr; min-height:100vh}}
    section {{display:grid; background:#171b1b; padding:16px; gap:12px; align-content:center}}
    section img {{display:none; width:100%; height:calc(100vh - 100px); object-fit:contain}}
    section img:first-child {{display:block}}
    figure {{margin:0 12px 0 0; display:inline-block; vertical-align:top; font-size:13px}}
    figure img {{max-height:92px; max-width:190px; object-fit:contain}}
    footer {{display:flex; align-items:center; gap:14px; color:white}}
    input {{flex:1; accent-color:#bad7b1}}
    aside {{align-self:center; padding:clamp(20px,4vw,60px); overflow-wrap:anywhere}}
    h1 {{font-size:26px; line-height:1.15; margin:14px 0}}
    small {{font-size:14px; color:#60635c}} .caption {{max-height:13vh; overflow:auto}}
    button {{font:inherit; border:1px solid #999c94; border-radius:6px; background:transparent;
        padding:9px 14px; cursor:pointer}} button:hover {{outline:2px solid currentColor}}
    .ok {{background:#194c40; color:white}} .wrong {{color:#8e3223}}
    nav {{display:flex; flex-wrap:wrap; gap:8px; margin:18px 0}}
    footer button {{color:white; min-width:106px; padding:6px}}
    </style>
    <main><section><div>{images}</div><footer>
    <button id="play">Повторить</button>
    <input type="range" min="1" max="{len(frames)}" value="1" aria-label="Кадр">
    <output>1 / {len(frames)}</output>
    </footer></section><aside>
    <small>Показ {obs.position} из {size}</small>
    <h1>{escape(", ".join(obs.authors))}</h1>
    <p>{escape(obs.source_url)}</p><small>{date}</small>
    <p class="caption">{escape(sample.caption or "Подпись не найдена")}</p>
    <p>Просмотры — {views}<br>Лайки — {_counter(obs.likes, pct["likes"])}
    <br>Комментарии — {_counter(obs.comments, pct["comments"])}
    <br>Репосты — {_counter(obs.reposts, pct["reposts"])}
    <br>Отправки — {_counter(obs.shares, pct["shares"])}</p>
    <small>Доли рассчитаны от просмотров. При округлении счётчиков значения примерные.</small>
    <div>{snippets}</div>
    <p>Сверьте авторов и счётчики по записи. Убедитесь, что ссылка ведёт
    на этот ролик. Если данных мало, отложите проверку.</p>
    <nav><button class="ok" value="correct">Совпадает</button>
    <button class="wrong" value="wrong">Ошибка</button>
    <button value="later">Продолжить позже</button></nav>
    <small>После сверки останутся результаты без имён, ссылок и кадров.</small>
    </aside></main></html>"""


@contextmanager
def viewer() -> Iterator[Page]:
    try:
        with sync_playwright() as pw, pw.chromium.launch(headless=False) as browser:
            yield browser.new_page(offline=True, viewport={"width": 1200, "height": 780})
    except Error:
        raise BrowserStopped("Окно сверки закрыто. Сверку можно продолжить позже.") from None


def review_sample(
    page: Page,
    row: Sample,
    frames: list[bytes],
    size: int,
    evidence: dict[str, bytes] | None = None,
) -> Verdict | None:
    page.set_content(_page(row, frames, size, evidence))
    choice = page.evaluate("""() => new Promise(resolve => {
        const input = document.querySelector("input");
        const images = Array.from(document.querySelectorAll("section img"));
        function show(n) {
            input.value = n;
            images.forEach((img, i) => img.style.display = i === n - 1 ? "block" : "none");
            document.querySelector("output").value = n + " / " + images.length;
        }
        let timer;
        function play() {
            clearInterval(timer);
            show(1);
            timer = setInterval(() => {
                if (+input.value === images.length) clearInterval(timer);
                else show(+input.value + 1);
            }, 400);
        }
        input.oninput = () => {clearInterval(timer); show(+input.value)};
        document.querySelector("#play").onclick = play;
        for (const b of document.querySelectorAll("nav button"))
            b.onclick = () => {clearInterval(timer); resolve(b.value)};
        play();
    })""")
    if choice == "correct":
        return "correct"
    if choice == "wrong":
        return "wrong"
    return None
