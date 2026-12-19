/* Записываем только дорожки выбранного плеера. Нет доступа к микрофону или экрану. */
async ({element, seconds, maxBytes, previous, after = null}) => {
    const keys = window[Symbol.for("reels.probe.players")]?.keys;
    const player = Array.from(document.querySelectorAll("video")).find(v => keys?.get(v) === element);
    if (!player || (previous && !previous.matches(player))) return {changed: true};
    const source = player.currentSrc;
    const sourceObject = player.srcObject;
    let changed = false;
    const samePlayer = () => !changed && player.isConnected && player.currentSrc === source &&
        player.srcObject === sourceObject;
    const matches = next => next === player && samePlayer();
    const mimeType = "video/webm;codecs=vp8,opus";
    if ((!player.captureStream && !(sourceObject instanceof MediaStream)) ||
        !window.MediaRecorder?.isTypeSupported(mimeType)) {
        return {issue: "unsupported"};
    }
    const failure = (error, fallback) => {
        if (error?.name === "SecurityError" || error?.name === "NotAllowedError") return "denied";
        if (error?.name === "NotSupportedError") return "unsupported";
        return fallback;
    };

    // В состоянии live дорожка может ещё не давать отсчётов. Проверяем только
    // при повторе. Без отсчётов Chromium иногда возвращает пустой WebM целиком.
    const audioReady = async tracks => {
        const probe = new MediaRecorder(new MediaStream(tracks));
        let timer;
        try {
            return await new Promise((resolve, reject) => {
                timer = setTimeout(() => resolve(false), 2000);
                probe.ondataavailable = e => {if (e.data.size) resolve(true)};
                probe.onerror = e => reject(e.error);
                probe.start(50);
            });
        } finally {
            clearTimeout(timer);
            if (probe.state !== "inactive") probe.stop();
        }
    };

    // При доступной перемотке начинаем с начала, иначе запоминаем фактическое смещение.
    if (after === null && Number.isFinite(player.duration) && player.currentTime > 0.1 &&
        player.seekable.length && player.seekable.start(0) === 0) {
        try {
            player.currentTime = 0;
            await new Promise(resolve => {
                const timer = setTimeout(resolve, 1500);
                player.addEventListener("seeked", () => {clearTimeout(timer); resolve()}, {once:true});
            });
        } catch { /* Плеер может запрещать перемотку. */ }
    }
    if (!samePlayer()) return {changed:true};
    let input, stream, drawing, timer, recorder, end;
    let seeked = false;
    const seek = () => { seeked = true };
    const stop = () => {
        if (recorder && recorder.state !== "inactive") recorder.stop();
    };
    const invalidate = () => {changed = true; stop()};
    const release = () => {
        clearTimeout(timer);
        clearInterval(drawing);
        player.removeEventListener("emptied", invalidate);
        player.removeEventListener("seeking", seek);
        stream?.getTracks().forEach(t => t.stop());
        input?.getTracks().forEach(t => t.stop());
    };
    try {
        input = sourceObject instanceof MediaStream ? sourceObject.clone() : player.captureStream();
        if (!input.getVideoTracks().length) {
            release();
            return {issue: "no_video", matches};
        }
        player.addEventListener("emptied", invalidate, {once:true});
        const tracks = input.getAudioTracks();
        const stalled = Boolean(previous) && tracks.length > 0 && !(await audioReady(tracks));
        if (!samePlayer()) {
            release();
            return {changed:true};
        }
        const start = player.currentTime;
        // Повторная проверка языка требует отдельного участка того же ролика.
        if (after !== null && (!Number.isFinite(after) || start < after || player.seeking)) {
            release();
            return {issue: "overlap", matches};
        }
        player.addEventListener("seeking", seek);
        const remaining = player.duration - start;
        const span = Number.isFinite(remaining) ? Math.min(seconds, Math.max(0, remaining - 0.2)) : 2;
        if (span < 0.6 || player.paused || !player.videoWidth || !player.videoHeight) {
            release();
            return {issue: span < 0.6 ? "short" : "not_ready", matches};
        }
        // При прямой записи плеера Chrome иногда терял последние секунды видео.
        // Ограничиваем поток пикселей и ставим кадры на одну временную шкалу со звуком.
        const canvas = document.createElement("canvas");
        const scale = Math.min(1, 960 / Math.max(player.videoWidth, player.videoHeight));
        canvas.width = 2 * Math.round(player.videoWidth * scale / 2);
        canvas.height = 2 * Math.round(player.videoHeight * scale / 2);
        const ctx = canvas.getContext("2d", {alpha: false});
        const draw = () => ctx.drawImage(player, 0, 0, canvas.width, canvas.height);
        draw();
        stream = canvas.captureStream();
        if (!stalled) {
            for (const track of tracks) stream.addTrack(track);
        }
        for (const track of input.getVideoTracks()) track.stop();
        const hasAudio = stream.getAudioTracks().length > 0;
        recorder = new MediaRecorder(stream, {
            mimeType: hasAudio ? mimeType : "video/webm;codecs=vp8",
            videoBitsPerSecond: 1400000
        });
        const chunks = [];
        let size = 0, issue, completed = false;
        const done = new Promise(resolve => {
            recorder.ondataavailable = e => {
                size += e.data.size;
                if (size > maxBytes) {issue = "too_large"; stop()}
                else if (e.data.size) chunks.push(e.data);
            };
            recorder.onerror = e => {
                issue = failure(e.error, "encoder");
                stop();
            };
            recorder.onstop = () => {
                end = seeked || player.seeking ? null : player.currentTime;
                completed = true;
                release();
                resolve();
            };
        });
        recorder.start(500);
        drawing = setInterval(() => {
            if (!samePlayer()) return invalidate();
            try { draw() } catch (e) { issue = failure(e, "draw"); stop() }
        }, 1000 / 15);
        timer = setTimeout(stop, span * 1000);
        return {
            span, matches,
            async finish(keep) {
                let timeout;
                try {
                    stop();
                    await Promise.race([done, new Promise(resolve => {
                        timeout = setTimeout(resolve, 3000);
                    })]);
                } finally {
                    clearTimeout(timeout);
                    release();
                }
                if (!keep || !samePlayer()) return {changed:true};
                if (issue) return {issue};
                if (!completed) return {issue:"timeout"};
                if (size < 4) return {issue:"empty"};
                const reader = new FileReader();
                return new Promise(resolve => {
                    reader.onerror = () => resolve({issue:"read"});
                    reader.onload = () => resolve({
                        data: reader.result.split(",")[1], start, end, hasAudio,
                        issue: stalled ? "audio_unavailable" : undefined
                    });
                    reader.readAsDataURL(new Blob(chunks, {type:"video/webm"}));
                });
            }
        };
    } catch (e) {
        stop();
        release();
        return {issue: failure(e, "setup"), matches};
    }
}
