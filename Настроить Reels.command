#!/bin/zsh -f
# Finder запускает этот файл из произвольной рабочей папки.
set -eu
umask 077
exec </dev/null
mac_app=${REELS_MAC_APP:-0}
if [[ "$mac_app" == 1 ]]; then
    # Только сообщения мастера попадают в приложение. Диагностика библиотек
    # может содержать пути, адреса серверов и параметры подключения.
    exec 3>&1 >/dev/null 2>&1
fi

setup_error() {
    if [[ "$mac_app" == 1 ]]; then
        print -ru3 -- "REELS_ERROR ${2:-$1}"
    else
        print -ru2 -- "$1"
    fi
    exit 1
}

stage() {
    if [[ "$mac_app" == 1 ]]; then print -ru3 -- "REELS_STAGE $1"; fi
}

cd "${0:A:h}" || setup_error 'Не удалось открыть папку программы.'
setup_args=(setup)
if (( $# > 0 )); then
    [[ $# = 1 && "$1" = --prepare ]] \
        || setup_error 'Откройте мастер без аргументов или укажите только --prepare для проверки установки.' \
            'Неверные параметры запуска мастера.'
    setup_args+=(--check-installation)
fi

print 'Мастер настройки Reels для Mac'
if [[ ! -f uv.lock || ! -f pyproject.toml || ! -d src/reels ]]; then
    setup_error 'Распакуйте проект целиком. Откройте «Настроить Reels.command» из его папки.' \
        'В загруженной версии Reels не хватает файлов. Повторите установку.'
fi
if [[ -L .venv-setup ]]; then
    setup_error 'Папка .venv-setup оказалась ссылкой. Распакуйте проект в новую папку.' \
        'Папка окружения оказалась ссылкой. Установка остановлена.'
fi

# Закреплённые сборки из https://github.com/astral-sh/uv/releases/tag/0.13.7
stage python
uv_version=0.13.7
sync_options=(--locked --no-dev --extra probe --extra media --python 3.13)
case "$(/usr/bin/uname -m)" in
    arm64)
        mac_version=$(/usr/bin/sw_vers -productVersion)
        if (( ${mac_version%%.*} < 14 )); then
            setup_error 'Для обработки видео на Mac с чипом Apple нужна macOS 14 или новее.'
        fi
        target=uv-aarch64-apple-darwin
        digest=81b811b57e4624df7ed3aac148e0359100d9962f3d9dce00aec533dc2e086731
        ;;
    x86_64)
        # В uv.lock у onnxruntime для macOS есть только сборка Apple Silicon.
        print 'На Intel доступен ручной отбор в Telegram без распознавания речи и оценки Codex.'
        sync_options+=(--no-install-package faster-whisper --no-install-package onnxruntime)
        target=uv-x86_64-apple-darwin
        digest=20c47e4c1f630b8abaff8c291fa9b9aa300fef92c4fbff95adf198b55287cda7
        ;;
    *) setup_error 'Поддерживаются Mac с чипом Apple или Intel x86_64.' ;;
esac

# В Терминале из Finder пути к локальным инструментам могут отсутствовать.
path+=("$HOME/.local/bin" /opt/homebrew/bin /usr/local/bin /opt/local/bin)
cache="$HOME/Library/Caches/instagram-reels-parser/$uv_version/$target"
autoload -Uz is-at-least
uv_bin=''
for dir in "$cache" "${path[@]}"; do
    [[ "$dir" = /* && -x "$dir/uv" && -f "$dir/uv" ]] || continue
    version=$("$dir/uv" --version 2>/dev/null) || continue
    version=${version#uv }
    version=${version%% *}
    if [[ "$version" = <->.<->.<-> ]] && is-at-least "$uv_version" "$version"; then
        uv_bin="$dir/uv"
        break
    fi
done

if [[ -z "$uv_bin" ]]; then
    print "Загружаем uv $uv_version с GitHub для установки Python и проверяем контрольную сумму…"
    /bin/mkdir -p "$cache" || setup_error 'Не удалось создать папку для uv. Проверьте права.'
    (
        work=$(/usr/bin/mktemp -d "$cache/.download.XXXXXXXX") \
            || setup_error 'Не удалось создать временную папку для загрузки uv.'
        trap '/bin/rm -rf -- "$work"' EXIT
        cd "$work" || setup_error 'Не удалось открыть временную папку для загрузки uv.'
        /usr/bin/curl -q -fsSL --proto '=https' --proto-redir '=https' --retry 2 \
            --connect-timeout 15 --max-time 180 --max-filesize 33554432 -o uv.tar.gz \
            "https://github.com/astral-sh/uv/releases/download/$uv_version/$target.tar.gz" \
            || setup_error 'Не удалось скачать uv. Проверьте подключение и повторите запуск.'
        print -r -- "$digest  uv.tar.gz" | /usr/bin/shasum -a 256 -c - \
            || setup_error 'Контрольная сумма uv не совпала. Установка остановлена.'
        /usr/bin/tar -xzf uv.tar.gz "$target/uv" \
            || setup_error 'Не удалось распаковать uv. Проверьте свободное место.'
        /bin/mv -f "$target/uv" "$cache/uv" \
            || setup_error 'Не удалось сохранить uv. Проверьте права на папку кэша.'
    )
    uv_bin="$cache/uv"
fi

unset VIRTUAL_ENV UV_ACTIVE UV_PROJECT UV_WORKING_DIR PYTHONPATH PYTHONHOME
export UV_PROJECT_ENVIRONMENT="$PWD/.venv-setup"
if [[ ! -x .venv-setup/bin/reels ]]; then
    print 'Настраиваем отдельное окружение. При необходимости uv загрузит Python 3.13 и библиотеки.'
    print 'Первый запуск может занять несколько минут. Оставьте это окно открытым.'
else
    print 'Проверяем установленные библиотеки…'
fi
"$uv_bin" sync "${sync_options[@]}" \
    || setup_error 'Не удалось подготовить окружение. Проверьте доступ к сети и свободное место.'
if [[ ! -f .venv-setup/bin/reels || ! -x .venv-setup/bin/reels ]]; then
    setup_error 'После установки не найден исполняемый файл Reels. Повторите установку в новой папке.' \
        'Не удалось подготовить файлы Reels. Повторите установку.'
fi
stage browser
if [[ ! -x '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome' ]]; then
    print 'Google Chrome не найден. Готовим отдельный браузер для Reels…'
    # Playwright использует свой кэш. Сохраняем сборки для других приложений и отката.
    .venv-setup/bin/python -I -m playwright install --no-shell --no-remove chromium \
        || setup_error 'Не удалось подготовить браузер. Проверьте подключение и повторите запуск.'
fi
if [[ "$mac_app" == 1 ]]; then
    if (( $# > 0 )); then
        stage check
        .venv-setup/bin/reels "${setup_args[@]}" \
            || setup_error 'Reels не прошёл проверку установки. Проверьте настройки и доступ к локальным данным.'
        exit 0
    fi
    stage start
    exec 1>&3 3>&-
fi
exec .venv-setup/bin/reels "${setup_args[@]}"
