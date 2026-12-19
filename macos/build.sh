#!/bin/bash
# Сборка для разработчика. Пользователю нужен только готовый образ или ZIP.
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build/macos
work=$(mktemp -d "$PWD/build/macos/dist.XXXXXXXX")
app="$work/Reels.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources" "$work/Reels.iconset"

xcrun swiftc macos/Icon.swift -o "$work/icon"
"$work/icon" "$work/Reels.iconset"
iconutil -c icns "$work/Reels.iconset" -o "$app/Contents/Resources/Reels.icns"
install -m 644 macos/Info.plist "$app/Contents/Info.plist"
install -m 644 "Install Reels.command" "$app/Contents/Resources/Install.command"
for arch in arm64 x86_64; do
    xcrun swiftc -swift-version 5 -O -module-name Reels -target "$arch-apple-macos13.0" \
        macos/Reels.swift macos/main.swift -o "$work/Reels-$arch"
done
lipo -create "$work/Reels-arm64" "$work/Reels-x86_64" -output "$app/Contents/MacOS/Reels"
codesign --force --sign - --timestamp=none --options runtime "$app"
codesign --verify --deep --strict --all-architectures "$app"

python3 -m zipfile -c "$work/Install-Reels-Mac.zip" "$app"
uv tool run --python 3.13 --from dmgbuild==2.0.0 --with ds-store==1.3.4 --with mac-alias==2.2.4 \
    dmgbuild -s macos/dmg.settings -D app="$app" -D background="$work/background.png" \
    Reels "$work/Reels-Mac.dmg"
mv "$work/Install-Reels-Mac.zip" "$work/Reels-Mac.dmg" .
macos/verify.sh
