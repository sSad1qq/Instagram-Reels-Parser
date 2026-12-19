#!/bin/bash
# Запускать в сеансе с экраном. Отдельный профиль, без сети и входа в аккаунты.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build/macos
work=$(mktemp -d "$PWD/build/macos/test.XXXXXXXX")
app="$work/Reels.app/Contents"
home=$(mktemp -d "/private/tmp/Reels Mac.XXXXXXXX")
mkdir -p "$app/MacOS" "$app/Resources" "$home/tmp"
cp macos/Info.plist "$app/"
xcrun swiftc -swift-version 5 -parse-as-library macos/Reels.swift macos/Smoke.swift -o "$app/MacOS/Reels"
cat > "$app/Resources/Install.command" <<'SCRIPT'
set -eu
[[ "$REELS_MAC_APP" == 1 && "$REELS_MAC_PARENT_PID" == "$PPID" && ! -t 0 && ! -t 1 ]]
echo $$ > "$HOME/child"
echo "REELS_STAGE start"
exec "$PYTHON" -s -m reels setup 2>"$HOME/python.log"
SCRIPT
codesign --force --sign - --options runtime "$work/Reels.app"
env -i REELS_SMOKE_HOME="$home" HOME="$home" TMPDIR="$home/tmp" PATH=/usr/bin:/bin:/usr/sbin:/sbin \
    PYTHONPATH="$PWD/src" PYTHON="$(command -v python3)" "$app/MacOS/Reels"
test -s "$home/wizard.png"
if kill -0 "$(cat "$home/child")" 2>/dev/null; then
    echo "После закрытия окна остался процесс мастера" >&2
    exit 1
fi
echo "Мастер открыт в WebKit и закрыт вместе с процессом. Снимок $home/wizard.png"
