/* Сверяем адрес, ссылку и число в одном снимке разметки. */
({code, author}) => {
    const visible = el => el.checkVisibility({visibilityProperty: true, opacityProperty: true}) &&
        el.getBoundingClientRect().width > 0 && el.getBoundingClientRect().height > 0;
    const shown = (root, selector) => Array.from(root.querySelectorAll(selector)).filter(visible);
    if (/^\/(?:accounts|challenge|checkpoint|suspended|captcha)(?:\/|$)/.test(location.pathname) ||
        shown(document, 'input[type=password],input[autocomplete=one-time-code],a[href^="/accounts/login/"],iframe[src*="captcha"],dialog[open],[role=dialog],[aria-modal=true]').length)
        return {stop: true};

    const isPost = path => path.match(/^\/(?:[\w.]+\/)?(?:p|reels?)\/([\w-]+)\/?$/)?.[1] === code;
    const matches = a => a && a.origin === location.origin && isPost(a.pathname);
    if (location.origin !== "https://www.instagram.com" ||
        (author ? location.pathname.replace(/\/$/, "") !== "/" + author + "/reels"
                : !isPost(location.pathname))) return {error: "адрес изменился"};
    if (!document.querySelector('a[href^="/direct/"], a[href^="/accounts/edit/"]'))
        return {wait: "вход не подтверждён"};

    // Для сверки остаётся только фрагмент с датой или счётчиком.
    function sample(node, value) {
        const r = node.getBoundingClientRect();
        if (r.top < 0 || r.bottom > innerHeight || r.left < 0 || r.right > innerWidth) {
            node.scrollIntoView({block: "center", behavior: "instant"});
            return {wait: "поле за пределами окна"};
        }
        // Левое меню и плавающие панели могут закрывать часть видимой плитки.
        const link = node.closest("a[href]");
        if (![0.12, 0.5, 0.88].every(fraction => link.contains(
            document.elementFromPoint(r.left + r.width * fraction, r.top + r.height / 2)
        ))) {
            node.scrollIntoView({block: "center", behavior: "instant"});
            return {wait: "поле перекрыто"};
        }
        const x = Math.max(0, Math.floor(r.left) - 3);
        const y = Math.max(0, Math.floor(r.top) - 3);
        return {value, clip: {x, y, width: Math.min(innerWidth, Math.ceil(r.right)+3)-x,
            height: Math.min(innerHeight, Math.ceil(r.bottom)+3)-y}};
    }

    if (!author) {
        const dates = shown(document, 'main time[datetime], article time[datetime]').filter(t => {
            const a = t.closest("a[href]");
            return matches(a) && !a.search && !a.hash && t.innerText.trim();
        });
        if (new Set(dates.map(t => t.dateTime)).size > 1)
            return {error: "противоречивые даты"};
        return dates.length ? sample(dates[0], dates[0].dateTime) : {wait: "нет даты публикации"};
    }

    const grid = shown(document, 'main a[href]').filter(a =>
        a.origin === location.origin && /^\/(?:[\w.]+\/)?(?:reels?|p)\/[\w-]+\/?$/.test(a.pathname));
    const tiles = grid.filter(matches);
    if (!grid.length) return {wait: "сетка не загрузилась"};
    if (!tiles.length) return {scroll: grid[grid.length - 1].pathname};
    if (tiles.length > 1) return {error: "несколько плиток с одним кодом"};
    const tile = tiles[0];
    const icons = shown(tile, 'svg[aria-label]').filter(icon =>
        /^(view count(?: icon)?|views?|plays?|play count(?: icon)?|просмотры?|значок (?:количества )?просмотров|количество просмотров)$/i.test(icon.ariaLabel));
    if (icons.length !== 1) {
        tile.scrollIntoView({block: "center", behavior: "instant"});
        return {wait: "нет значка просмотров"};
    }
    for (let box = icons[0].parentElement; box && tile.contains(box); box = box.parentElement) {
        if (shown(box, 'svg[aria-label]').some(i => i !== icons[0])) break;
        const text = box.innerText?.trim();
        if (text && /\d/.test(text) && text.length <= 40) return sample(box, text);
    }
    return {wait: "нет числа просмотров"};
}
