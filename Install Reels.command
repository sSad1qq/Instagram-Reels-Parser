#!/bin/zsh -f
# Один и тот же файл запускает первую установку и проверку обновлений из main.
set -eu
setopt pipefail
umask 077
# Установщик и мастер не запрашивают ввод в Терминале.
exec </dev/null
export PATH="/usr/bin:/bin:/usr/sbin:/sbin:$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin"
unset PYTHONHOME PYTHONPATH VIRTUAL_ENV UV_PROJECT_ENVIRONMENT UV_PROJECT UV_WORKING_DIR

mac_app=${REELS_MAC_APP:-0}
if [[ "$mac_app" == 1 ]]; then
    # Не передаём приложению диагностику curl, tar и zsh с локальными путями.
    exec 2>/dev/null
fi

repo=sSad1qq/Instagram-Reels-Parser
app="$HOME/Library/Application Support/instagram-reels-parser-app"
versions="$app/versions"
installer="Install Reels.command"
shortcut="Запустить Reels.command"
entry="$app/$installer"
work='' candidate='' current='' previous=''
install_error='Не удалось установить Reels. Проверьте подключение к интернету и повторите попытку.'

fail() {
    if [[ "$mac_app" == 1 ]]; then
        print -r -- "REELS_ERROR ${2:-$1}"
    else
        print -ru2 -- "$1"
    fi
    exit 1
}

stage() {
    if [[ "$mac_app" == 1 ]]; then print -r -- "REELS_STAGE $1"; fi
}

notice() {
    if [[ "$mac_app" != 1 ]]; then print -r -- "$1"; fi
}

cleanup() {
    # Удаляем только новые временные каталоги этого запуска.
    if [[ -n "$work" ]]; then /bin/rm -rf -- "$work"; fi
    if [[ -n "$candidate" && ! -e "$candidate/.ready" ]]; then
        /bin/rm -rf -- "$candidate"
    fi
}

valid_sha() {
    [[ "$1" =~ '^([0-9a-f]{40}|[0-9a-f]{64})$' ]]
}

installed() {
    local id="$1" dir="$versions/$1"
    [[ "$id" =~ '^([0-9a-f]{40}|[0-9a-f]{64})\.[a-zA-Z0-9]{8}$' &&
        ! -L "$dir" && -f "$dir/.ready" && -x "$dir/.venv-setup/bin/reels" &&
        -f "$dir/$installer" ]]
}

download() {
    /usr/bin/curl -q -fsSL --proto '=https' --proto-redir '=https' \
        --connect-timeout 5 --max-time "$1" --max-filesize "$2" \
        -H "Accept: $3" -o "$4" "$5" >/dev/null
}

prepare() {
    local script="$candidate/Настроить Reels.command" message
    if [[ "$mac_app" != 1 ]]; then
        /bin/zsh -f "$script" --prepare
        return
    fi
    # Старые версии пишут подсказки для Терминала. Передаём только события.
    # Ошибка подготовки окончательна, только если нет рабочей версии.
    /bin/zsh -f "$script" --prepare | while IFS= read -r message; do
        case "$message" in
            'REELS_STAGE '*) print -r -- "$message" ;;
            'REELS_ERROR '*) install_error=${message#REELS_ERROR } ;;
        esac
    done
}

snapshot() {
    local sha="$1" archive="$work/source.tar.gz" prefix="Instagram-Reels-Parser-$1"
    stage download
    notice "Загружаем Reels ${sha[1,10]} с GitHub…"
    download 120 33554432 application/octet-stream "$archive" \
        "https://codeload.github.com/$repo/tar.gz/$sha" || return 1
    install_error='Не удалось проверить или распаковать архив Reels. Повторите установку.'
    # Архив конкретного коммита, только обычные файлы и каталоги под одним корнем.
    /usr/bin/tar -tzf "$archive" | /usr/bin/awk -v prefix="$prefix/" '
        index($0, prefix) != 1 || /(^|\/)\.\.(\/|$)/ {bad=1}
        END {exit (bad || !NR)}' || return 1
    /usr/bin/tar -tvzf "$archive" | /usr/bin/awk '
        !/^[-d]/ {bad=1} END {exit (bad || !NR)}' || return 1

    # Перемещать готовое окружение нельзя. В нём записаны абсолютные пути.
    candidate=$(/usr/bin/mktemp -d "$versions/$sha.XXXXXXXX") || return 1
    /usr/bin/tar -xzf "$archive" -C "$candidate" --strip-components=1 \
        "$prefix/$installer" "$prefix/Настроить Reels.command" "$prefix/pyproject.toml" \
        "$prefix/uv.lock" "$prefix/.python-version" "$prefix/README.md" \
        "$prefix/LICENSE" "$prefix/src/reels" || return 1
    [[ -f "$candidate/src/reels/runtime/setup_check.py" && -f "$candidate/src/reels/runtime/setup_web.py" &&
        -f "$candidate/$installer" && -f "$candidate/Настроить Reels.command" ]] || return 1
    /bin/zsh -fn "$candidate/$installer" || return 1
    install_error='Не удалось подготовить Reels. Проверьте свободное место и повторите попытку.'
    prepare || return 1
    [[ -x "$candidate/.venv-setup/bin/reels" ]] || return 1
    print -r -- "$sha" > "$candidate/.ready" || return 1
    activate "${candidate:t}"
}

activate() {
    local new="$1" old="$previous"
    installed "$new" || return 1
    print -rl -- "$new" "$current" > "$work/active" || return 1
    # Единственная точка переключения. Прежняя версия остаётся для отката.
    /bin/mv -f "$work/active" "$app/active" || return 1
    previous="$current"
    current="$new"
    candidate=''
    if [[ "$old" != "$current" && "$old" != "$previous" ]] && installed "$old"; then
        # Удаляем только третью, более старую копию программы с нашей меткой.
        if [[ "$(<"$versions/$old/.ready")" == "${old%%.*}" ]]; then
            /bin/rm -rf -- "$versions/$old" || print -ru2 'Не удалось очистить старую версию.'
        fi
    fi
    notice "Активная версия Reels — ${current[1,10]}."
}

update() {
    local sha
    stage update
    notice 'Проверяем обновления Reels на GitHub…'
    download 12 256 application/vnd.github.sha "$work/latest" \
        "https://api.github.com/repos/$repo/commits/main" || return 1
    sha=$(<"$work/latest")
    valid_sha "$sha" || return 1
    if [[ "$sha" == "${current%%.*}" ]]; then
        notice 'Установлена последняя версия.'
    elif [[ "$sha" == "${previous%%.*}" && -n "$current" ]]; then
        notice 'Остаёмся на выбранной версии до следующего обновления.'
    else
        snapshot "$sha" || return 1
    fi
}

make_shortcut() {
    local dest dir
    /bin/cp "$versions/$current/$installer" "$work/launcher" || return 1
    /bin/chmod 700 "$work/launcher" || return 1
    /bin/mv -f "$work/launcher" "$entry" || return 1
    for dir in "$HOME/Desktop" "$HOME/Applications" "$HOME"; do
        if [[ "$dir" == "$HOME/Applications" && ! -e "$dir" ]]; then
            /bin/mkdir -p "$dir" 2>/dev/null || continue
        fi
        [[ -d "$dir" ]] || continue
        dest="$dir/$shortcut"
        if [[ -L "$dest" && "$(/usr/bin/readlink "$dest")" == "$entry" ]] ||
           { [[ ! -e "$dest" && ! -L "$dest" ]] && /bin/ln -s "$entry" "$dest" 2>/dev/null; }; then
            print -r -- "Для следующего запуска откройте «$dest»."
            return 0
        fi
    done
    return 1
}

main() {
    [[ $# -eq 0 || ( $# -eq 1 && "$1" == --rollback ) ]] ||
        fail 'Допустим только параметр --rollback.' 'Неверные параметры запуска Reels.'
    notice 'Оставьте это окно открытым. Настройка продолжится в браузере.'
    [[ "$HOME" == /* && "$HOME" != / ]] || fail 'Не найдена домашняя папка пользователя.'
    [[ ! -L "$app" && ! -L "$versions" && ! -L "$app/active" && ! -L "$app/install.lock" ]] ||
        fail 'Проверьте папку установки Reels. В ней обнаружена подмена пути ссылкой.'
    /bin/mkdir -p "$versions" || fail 'Не удалось создать папку программы.'
    [[ -O "$app" && -O "$versions" ]] || fail 'Папка программы принадлежит другому пользователю.'
    if [[ -n "${REELS_HOME:-}" ]]; then
        [[ "${REELS_HOME:A}" != "$app" && "${REELS_HOME:A}" != "$app/"* ]] ||
            fail 'Укажите каталог данных вне папки установки программы.'
    fi
    zmodload zsh/system || fail 'Не удалось загрузить системный модуль блокировки.'
    : >> "$app/install.lock" || fail 'Не удалось открыть файл блокировки установки.'
    # Сохраняем системную блокировку при передаче управления мастеру.
    zsystem flock -t 0 -e -f lockfd "$app/install.lock" || fail 'Установка или мастер Reels уже открыты.'
    work=$(/usr/bin/mktemp -d "$app/.install.XXXXXXXX") ||
        fail 'Не удалось создать временную папку установки. Проверьте свободное место.'
    trap cleanup EXIT
    if [[ -f "$app/active" ]]; then
        { read -r current && read -r previous; } < "$app/active" || fail 'Не удалось прочитать список установленных версий.'
        if ! installed "$current"; then
            if installed "$previous"; then current="$previous"; else current=''; fi
            previous=''
        fi
    fi
    if [[ "$mac_app" != 1 && ! -f "$app/active" && ( -e "$entry" || -L "$entry" ) ]]; then
        fail 'В папке установки уже есть посторонний файл с именем Install Reels.command.'
    fi
    if [[ "${1:-}" == --rollback ]]; then
        stage rollback
        installed "$previous" || fail 'Предыдущая версия не найдена.'
        stage check
        "$versions/$previous/.venv-setup/bin/reels" setup --check-installation >&2 ||
            fail 'Предыдущая версия не прошла проверку. Текущая установка сохранена.'
        activate "$previous" || fail 'Не удалось переключить версию.'
    elif ! update; then
        installed "$current" || fail 'Не удалось установить Reels. Исправьте ошибку выше и откройте установщик ещё раз.' "$install_error"
        stage offline
        print -ru2 'Не удалось обновить Reels. Запускаем последнюю рабочую версию.'
    fi
    if [[ "$mac_app" != 1 ]]; then
        make_shortcut || print -ru2 'Ярлык недоступен. Для повторного запуска используйте Install Reels.command.'
    fi
    cleanup
    trap - EXIT
    cd "$versions/$current" || fail 'Не удалось открыть папку установленной версии Reels.'
    stage start
    exec .venv-setup/bin/reels setup
}

main "$@"
