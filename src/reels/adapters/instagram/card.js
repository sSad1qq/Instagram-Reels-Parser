/* Считываем за один вызов только видимую карточку. Не обращаемся к хранилищам браузера. */
(action) => {
    const all = (root, selector) => Array.from(root.querySelectorAll(selector));
    function visible(node) {
        const r = node.getBoundingClientRect();
        return r.height > 0 && r.width > 0 && r.bottom > 0 && r.top < innerHeight &&
            r.right > 0 && r.left < innerWidth && node.checkVisibility({visibilityProperty: true});
    }
    const shown = (root, selector) => all(root, selector).filter(visible);
    if (!/^\/(?:[\w.]+\/)?reels?(?:\/[\w-]+)?\/?$/.test(location.pathname) ||
        shown(document, 'input[type=password],input[autocomplete=one-time-code],a[href^="/accounts/login/"],iframe[src*="captcha"]').length) {
        return {stop: "Требуется ручная проверка входа"};
    }
    if (shown(document, '[role=dialog],dialog[open],[aria-modal=true]').length) {
        return {stop: "Открыто диалоговое окно Instagram"};
    }
    if (!document.querySelector('a[href^="/direct/"], a[href^="/accounts/edit/"]')) {
        return {wait: "Не подтверждён вход в Instagram"};
    }

    // При прокрутке соседний плеер может уже воспроизводить видео.
    const players = shown(document, "video").filter(v => {
        const r = v.getBoundingClientRect();
        const height = Math.min(innerHeight, r.bottom) - Math.max(0, r.top);
        const width = Math.min(innerWidth, r.right) - Math.max(0, r.left);
        return height >= 0.65 * Math.min(innerHeight, r.height) &&
            width >= 0.65 * r.width && r.width >= 160 && r.height >= 200;
    });
    if (players.length !== 1) return {wait: "Не удалось выделить один плеер"};
    const video = players[0];
    const rect = video.getBoundingClientRect();
    const state = window[Symbol.for("reels.probe.players")] ??= {keys: new WeakMap(), next: 1};
    if (!state.keys.has(video)) state.keys.set(video, state.next++);
    // Плеер могут переиспользовать. Адрес и поток для сравнения остаются в браузере.
    state.sources ??= new WeakMap();
    let source = state.sources.get(video);
    if (!source || source.url !== video.currentSrc || source.stream !== video.srcObject) {
        source = {url: video.currentSrc, stream: video.srcObject, id: crypto.randomUUID()};
        state.sources.set(video, source);
    }

    // Берём общий контейнер плеера и кнопок, не заходя в соседнюю карточку.
    let card = video;
    for (let parent = video.parentElement; parent && parent !== document.body; parent = parent.parentElement) {
        if (parent.querySelectorAll("video").length !== 1 ||
            parent.querySelector('nav, a[href^="/direct/"]')) break;
        card = parent;
        if (parent.matches("article, [role=article]")) break;
    }
    const links = shown(card, "a[href]");
    const canonical = links.filter(a => /^\/(?:[\w.]+\/)?reels?\/[\w-]+\/?$/.test(a.pathname))
        .map(a => a.origin + a.pathname);
    // В ленте профиль часто ведёт на /имя/reels/, а не на /имя/.
    const profiles = links.filter(a => a.origin === location.origin &&
        /^\/[\w.]{1,30}\/(?:reels\/?)?$/.test(a.pathname))
        .filter(a => !/^\/(?:reels|explore|stories|direct|accounts|audio|p|reel|about)\//.test(a.pathname));
    const authors = profiles.filter(a => !a.closest('h1, [data-caption], div[dir="auto"]'))
        .filter(a => a.querySelector("img") || a.innerText.trim() === a.pathname.split("/")[1])
        .map(a => a.pathname.split("/")[1]);
    // У даты публикации может быть ссылка /p/код/, у комментария — свой путь или параметры.
    const dates = shown(card, "time[datetime]").flatMap(t => {
        const link = t.closest("a[href]");
        if (!link || link.origin !== location.origin || link.search || link.hash ||
            !t.innerText.trim() || !t.checkVisibility({opacityProperty: true})) return [];
        const code = link.pathname.match(/^\/(?:[\w.]{1,30}\/)?(?:p|reels?)\/([\w-]+)\/?$/)?.[1];
        return code && t.dateTime ? [[code, t.dateTime]] : [];
    });
    const caption = shown(card, 'h1, [data-caption], [role="presentation"] [role="button"] div[dir="auto"]')
        .find(n => !n.closest("a") && n.innerText.trim() && n.getBoundingClientRect().left < rect.right);
    // Метка Instagram находится в отдельной кнопке. Текст подписи и соседние
    // публикации не должны менять решение о записи выбранного плеера.
    function aiLabel() {
        for (const el of shown(card, 'button,[role="button"]')) {
            if (el.closest('h1,[data-caption]') || caption?.contains(el) || el.contains(caption ?? null) ||
                !el.checkVisibility({visibilityProperty: true, opacityProperty: true})) continue;
            for (const value of [el.innerText, el.ariaLabel]) {
                const label = value?.trim().replace(/\s+/g, " ").replace(/[‐‑]/g, "-").toLowerCase();
                if (label === "ai content") return "AI content";
                if (label === "ai-generated profile") return "AI-generated profile";
            }
        }
        return null;
    }
    const indicators = shown(card, 'svg[aria-label],button[aria-label],[role=button][aria-label]');
    if (action === "menu") {
        const more = indicators.filter(i => /^(more|more options|ещё|еще|дополнительно)$/i.test(i.ariaLabel));
        return more.length === 1 ? more[0] : null;
    }
    function metric(pattern) {
        // У Share подпись может быть и на кнопке, и на вложенном значке.
        // До соседнего счётчика подниматься нельзя, даже если свой скрыт.
        const icons = indicators.filter(el => pattern.test(el.ariaLabel));
        const values = new Set();
        for (const icon of icons) {
            for (let el = icon; el && el !== card; el = el.parentElement) {
                if (indicators.some(other => el.contains(other) && !icons.includes(other))) break;
                const text = el.innerText?.trim();
                if (text && /\d/.test(text)) {
                    if (text.length <= 40) values.add(text);
                    break;
                }
            }
        }
        return values.size === 1 ? [...values][0] : null;
    }
    let pixels = null;
    try {
        const c = document.createElement("canvas");
        c.width = 16;
        c.height = 24;
        const ctx = c.getContext("2d");
        ctx.drawImage(video, 0, 0, c.width, c.height);
        // В результат попадает только отпечаток кадра для сравнения двух моментов.
        pixels = ctx.getImageData(0, 0, c.width, c.height).data.reduce(
            (hash, byte) => Math.imul(hash ^ byte, 16777619), 2166136261);
    } catch { /* Изображение недоступно для чтения. */ }
    const x = Math.max(0, rect.x);
    const y = Math.max(0, rect.y);
    const played = video.played;
    return {
        element: state.keys.get(video),
        sourceId: source.url || source.stream ? source.id : null,
        duration: Number.isFinite(video.duration) ? video.duration : null,
        playedTo: played.length ? played.end(played.length - 1) : 0,
        rate: video.playbackRate,
        path: location.origin + location.pathname,
        canonical, authors: Array.from(new Set(authors)),
        caption: caption?.innerText.trim().slice(0, 2200) || null,
        aiLabel: aiLabel(),
        dates,
        views: metric(/^(views?|plays?|просмотры?|воспроизведения)$/i),
        likes: metric(/^(like|unlike|нравится|не нравится|отменить отметку .нравится.)$/i),
        comments: metric(/^(comment|comments|комментарии|комментировать|оставить комментарий)$/i),
        reposts: metric(/^(repost(?:s| post)?|undo repost|remove repost|репосты?|сделать репост|отменить репост)$/i),
        shares: metric(/^(share(?: post(?: by .+)?)?|send|поделиться(?: публикацией)?|отправить)$/i),
        clip: {x, y, width: Math.min(innerWidth, rect.right + 80) - x, height: Math.min(innerHeight, rect.bottom) - y},
        pixels,
        clock: video.currentTime,
        frames: video.getVideoPlaybackQuality().totalVideoFrames,
        ready: !video.paused && video.readyState >= 2 && video.videoWidth > 0,
        audioBytes: video.webkitAudioDecodedByteCount || 0,
        hasAudio: Boolean(video.audioTracks?.length || video.srcObject?.getAudioTracks?.().length)
    };
}
