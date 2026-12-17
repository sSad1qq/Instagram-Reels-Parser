/* Записываем только дорожки выбранного плеера. Нет доступа к микрофону или экрану. */
async ({element, seconds, maxBytes}) => {
    const keys = window[Symbol.for("reels.probe.players")]?.keys;
    const player = Array.from(document.querySelectorAll("video")).find(v => keys?.get(v) === element);
    if (!player) return {changed: true};
    const source = player.currentSrc;
    const sourceObject = player.srcObject;
    const samePlayer = () => player.isConnected && player.currentSrc === source &&
        player.srcObject === sourceObject;
    const mimeType = "video/webm;codecs=vp8,opus";
    if (!player.captureStream || !window.MediaRecorder?.isTypeSupported(mimeType)) return {};

    // При доступной перемотке начинаем с начала, иначе запоминаем фактическое смещение.
    if (Number.isFinite(player.duration) && player.currentTime > 0.1 &&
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
    const start = player.currentTime;
    const remaining = player.duration - start;
    const span = Number.isFinite(remaining) ? Math.min(seconds, Math.max(0, remaining - 0.2)) : 2;
    if (span < 0.6 || player.paused) return {};
    let input, stream, drawing;
    const release = () => {
        clearInterval(drawing);
        stream?.getTracks().forEach(t => t.stop());
        input?.getTracks().forEach(t => t.stop());
    };
    try {
        input = sourceObject instanceof MediaStream ? sourceObject.clone() : player.captureStream();
        if (!input.getVideoTracks().length) {
            release();
            return {};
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
        for (const track of input.getAudioTracks()) stream.addTrack(track);
        for (const track of input.getVideoTracks()) track.stop();
        const recorder = new MediaRecorder(stream, {mimeType, videoBitsPerSecond: 1400000});
        const hasAudio = stream.getAudioTracks().length > 0;
        const chunks = [];
        let size = 0, failed = false, changed = false, completed = false;
        const stop = () => {if (recorder.state !== "inactive") recorder.stop()};
        const invalidate = () => {changed = true; stop()};
        const done = new Promise(resolve => {
            recorder.ondataavailable = e => {
                size += e.data.size;
                if (size > maxBytes) {failed = true; stop()}
                else if (e.data.size) chunks.push(e.data);
            };
            recorder.onerror = () => {failed = true; stop()};
            recorder.onstop = () => {
                completed = true;
                release();
                resolve();
            };
        });
        recorder.start(500);
        drawing = setInterval(() => {
            if (!samePlayer()) return invalidate();
            try { draw() } catch { failed = true; stop() }
        }, 1000 / 15);
        player.addEventListener("emptied", invalidate, {once:true});
        const timer = setTimeout(stop, span * 1000);
        return {
            span,
            async finish(keep) {
                clearTimeout(timer);
                stop();
                await Promise.race([done, new Promise(resolve => setTimeout(resolve, 3000))]);
                player.removeEventListener("emptied", invalidate);
                release();
                if (changed || !samePlayer()) return {changed:true};
                if (!keep || !completed || failed || !size) return {};
                const reader = new FileReader();
                return new Promise(resolve => {
                    reader.onerror = () => resolve({});
                    reader.onload = () => resolve({
                        data: reader.result.split(",")[1], start, hasAudio
                    });
                    reader.readAsDataURL(new Blob(chunks, {type:"video/webm"}));
                });
            }
        };
    } catch {
        release();
        return {};
    }
}
