#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
app=".build/Mac Relay.app"
version=$(plutil -extract CFBundleShortVersionString raw "$app/Contents/Info.plist")
[[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
name="Mac-Relay-$version-macos-arm64.zip"
mkdir -p .build/dist
stage=$(mktemp -d .build/verify.XXXXXX)
trap 'rm -rf "$stage"' EXIT
ditto -c -k --keepParent "$app" "$stage/$name"
ditto -x -k "$stage/$name" "$stage/check"
bundle="$stage/check/Mac Relay.app"
codesign --verify --deep --strict "$bundle"
test "$(lipo -archs "$bundle/Contents/MacOS/MacRelay")" = arm64
test -f "$bundle/Contents/Resources/relay.py"
test -f "$bundle/Contents/Resources/guest.sh"
test -x "$bundle/Contents/Resources/image.sh"
mv "$stage/$name" ".build/dist/$name"
cd .build/dist
shasum -a 256 "$name" > "$name.sha256"
shasum -a 256 -c "$name.sha256"
