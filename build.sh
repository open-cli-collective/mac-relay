#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
app=".build/Mac Relay.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
swiftc -swift-version 6 -O Menu.swift -o "$app/Contents/MacOS/MacRelay"
cp relay.py guest.sh "$app/Contents/Resources/"
cat > "$app/Contents/Info.plist" <<'PLIST'
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>org.open-cli-collective.mac-relay</string>
<key>CFBundleExecutable</key><string>MacRelay</string>
<key>CFBundleName</key><string>Mac Relay</string>
<key>CFBundlePackageType</key><string>APPL</string>
<key>CFBundleVersion</key><string>1</string>
<key>LSUIElement</key><true/>
</dict></plist>
PLIST
codesign --force --sign - "$app"
codesign --verify --strict "$app"
