#!/bin/bash
# Build and test a new mac-relay-base, then swap it in. Safe while the runner is on.
set -euo pipefail
export PATH="/opt/homebrew/bin:$PATH"
here=$(cd "$(dirname "$0")" && pwd)
# Review upstream changes before moving this pin.
source=${1:-ghcr.io/cirruslabs/macos-sequoia-base@sha256:9221c8e58f8c16d20571fd17ea6ede7655cfb0256a9a5efc947bf81280949738}
base=mac-relay-base
next=mac-relay-base-next
check=mac-relay-base-check
old=mac-relay-base-old
# Upstream ships 50 GB, over half of it used. Space is only taken as a job fills it.
disk_gb=100

exists() { grep -Fxq "$1" <<< "$(tart list --source local --quiet)"; }
discard() {
  if exists "$1"; then
    tart stop --timeout 8 "$1" 2>/dev/null || true
    tart delete "$1"
  fi
}
start() {
  tart run --no-graphics --no-clipboard --no-audio "$1" >/dev/null 2>&1 &
  for _ in $(seq 90); do
    if tart exec "$1" /usr/bin/true 2>/dev/null; then return; fi
    kill -0 $! 2>/dev/null || break
    sleep 2
  done
  echo "$1 did not start. A Mac can run two macOS VMs at once." >&2
  return 1
}
cleanup() {
  discard "$check"
  discard "$next"
}

# Finish a swap that was interrupted between its two renames.
if ! exists "$base" && exists "$old"; then tart rename "$old" "$base"; fi
cleanup
trap cleanup EXIT

echo "Building from $source"
tart clone "$source" "$next"
tart set "$next" --disk-size "$disk_gb"
start "$next"
tart exec -i "$next" /bin/bash -s "$disk_gb" <<'GUEST'
set -euo pipefail
export PATH="/opt/homebrew/bin:$PATH"
# Tart's guest agent grows macOS into the larger disk soon after boot.
size() { df -g /System/Volumes/Data | awk 'NR == 2 {print $2}'; }
for _ in $(seq 60); do
  if (($(size) >= $1 * 9 / 10)); then break; fi
  sleep 1
done
brew install --cask google-chrome
codesign --verify --deep -R='anchor apple generic and certificate leaf[subject.OU] = "EQHXZ8M8AV"' "/Applications/Google Chrome.app"
sync
GUEST
# The connection drops as the VM shuts down.
tart exec "$next" sudo -n /sbin/shutdown -h now 2>/dev/null || true
wait

echo "Testing a clone"
tart clone "$next" "$check"
start "$check"
tart exec "$check" /bin/bash -c "$(cat "$here/guest.sh")" >/dev/null
tart exec -i "$check" /bin/bash -s "$disk_gb" <<'GUEST'
set -euo pipefail
size=$(df -g /System/Volumes/Data | awk 'NR == 2 {print $2}')
echo "Disk: ${size} GiB, $(df -g /System/Volumes/Data | awk 'NR == 2 {print $4}') GiB free"
# df counts in GiB, and macOS reserves a little.
if ((size < $1 * 9 / 10)); then
  echo "macOS did not grow into the ${1} GB disk" >&2
  exit 1
fi
cd "$(mktemp -d)"
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --version
"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" --headless \
  --user-data-dir="$PWD/profile" --screenshot="$PWD/page.png" 'data:text/html,<h1>ok</h1>' >/dev/null 2>&1 &
for _ in $(seq 30); do
  if [ -s page.png ]; then exit 0; fi
  sleep 1
done
echo "Chrome did not render a page" >&2
exit 1
GUEST
discard "$check"
wait

discard "$old"
if exists "$base"; then tart rename "$base" "$old"; fi
tart rename "$next" "$base"
discard "$old"
echo "$base is ready. The next VM uses it."
