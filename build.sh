#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
version=${1:-0.0.0}
[[ $version =~ ^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$ ]] || {
  echo "Expected a numeric MAJOR.MINOR.PATCH version" >&2
  exit 1
}
app=".build/Mac Relay.app"
# Always assemble a clean bundle. Avoid carrying stale resources into a release.
mkdir -p .build
stage=$(mktemp -d .build/stage.XXXXXX)
trap 'rm -rf "$stage"' EXIT
destination="$app"
app="$stage/Mac Relay.app"
mkdir -p "$app/Contents/MacOS" "$app/Contents/Resources"
swiftc -target arm64-apple-macos13.0 -swift-version 6 -O Menu.swift -o "$app/Contents/MacOS/MacRelay"
cp relay.py guest.sh image.sh "$app/Contents/Resources/"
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
plutil -insert CFBundleShortVersionString -string "$version" "$app/Contents/Info.plist"
plutil -replace CFBundleVersion -string "$version" "$app/Contents/Info.plist"
plutil -insert LSMinimumSystemVersion -string 13.0 "$app/Contents/Info.plist"
test "$(lipo -archs "$app/Contents/MacOS/MacRelay")" = arm64
codesign --force --sign - "$app"
codesign --verify --strict "$app"
rm -rf "$destination"
mv "$app" "$destination"
