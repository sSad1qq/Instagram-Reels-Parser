#!/bin/zsh
# Для локального каталога bot06 после первой сборки.
set -eu
cd "${0:A:h}/.."
url=http://127.0.0.1:8765/

viewer_ready() {
    /usr/bin/curl --noproxy '*' -fs --max-time 2 "${url}api/catalog" |
        /usr/bin/grep -Fq '"trial":"bot06"'
}

if viewer_ready; then
    /usr/bin/open "$url"
    exit 0
fi
if [[ ! -x .venv/bin/reels || ! -f src/reels/runtime/dist/index.html ]]; then
    print 'Сначала установите зависимости и соберите каталог по инструкции в README.md.'
    exit 1
fi

# Окно откроется после первого успешного чтения каталога.
(
    for attempt in {1..60}; do
        kill -0 "$$" 2>/dev/null || break
        if viewer_ready; then
            /usr/bin/open "$url"
            break
        fi
        sleep 0.25
    done
) &
exec .venv/bin/reels viewer --trial bot06 --port 8765
