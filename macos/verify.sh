#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p build/macos
work=$(mktemp -d "$PWD/build/macos/verify.XXXXXXXX")
xcrun swiftc -swift-version 5 -typecheck macos/Reels.swift macos/main.swift
xcrun swiftc -swift-version 5 -parse-as-library -typecheck macos/Reels.swift macos/Smoke.swift
ditto -x -k Install-Reels-Mac.zip "$work"
app="$work/Reels.app"
cmp "Install Reels.command" "$app/Contents/Resources/Install.command"
cmp macos/Info.plist "$app/Contents/Info.plist"
test -x "$app/Contents/MacOS/Reels"
test -s "$app/Contents/Resources/Reels.icns"
for arch in arm64 x86_64; do
    lipo "$app/Contents/MacOS/Reels" -verify_arch "$arch"
done
codesign --verify --deep --strict --all-architectures "$app"
hdiutil verify -quiet Reels-Mac.dmg
mkdir "$work/volume"
hdiutil attach -quiet -readonly -nobrowse -noautoopen -mountpoint "$work/volume" Reels-Mac.dmg
trap 'hdiutil detach -quiet "$work/volume"' EXIT
test "$(readlink "$work/volume/Applications")" = /Applications
codesign --verify --deep --strict --all-architectures "$work/volume/Reels.app"
diff -qr "$app" "$work/volume/Reels.app"
echo "Приложение в DMG и ZIP совпадает. Обе архитектуры проверены."
