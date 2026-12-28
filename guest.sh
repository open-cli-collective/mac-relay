#!/bin/bash
# Runs inside the disposable guest, before receiving any runner configuration.
set -euo pipefail
export PATH="/opt/homebrew/bin:/sbin:/usr/sbin:$PATH"
test "$(uname -m)" = arm64
test "$(sw_vers -productVersion | cut -d. -f1)" = 15
xcrun --find clang
# pfctl prints notices on every use. Show them only if it fails.
firewall() {
  local output
  output=$(sudo -n pfctl "$@" 2>&1) || { echo "$output" >&2; return 1; }
}
# The base image has well-known credentials. Disable remote login and block
# connections to local networks, allowing DHCP and the guest's DNS resolvers.
sudo -n /bin/launchctl disable system/com.openssh.sshd
sudo -n /bin/launchctl bootout system/com.openssh.sshd || true
{
  echo 'set skip on lo0'
  echo 'block drop in all'
  echo 'pass out inet all keep state'
  echo 'block drop out quick inet6 all'
  echo 'pass out quick proto udp from any port 68 to any port 67'
  echo 'pass in quick proto udp from any port 67 to any port 68'
  scutil --dns | awk '/nameserver\[[0-9]+\] : [0-9.]+$/ {print "pass out quick inet proto { tcp udp } to " $3 " port 53"}' | sort -u
  echo 'block drop out quick inet to { 10.0.0.0/8 100.64.0.0/10 169.254.0.0/16 172.16.0.0/12 192.168.0.0/16 224.0.0.0/4 }'
} | firewall -f -
firewall -E
# Tell the controller which run this VM serves. A failing hook would fail the job.
cat > "$HOME/relay-job-started.sh" <<'HOOK'
#!/bin/bash
echo "$GITHUB_REPOSITORY $GITHUB_RUN_ID $GITHUB_RUN_ATTEMPT" > "$HOME/relay-job"
exit 0
HOOK
chmod +x "$HOME/relay-job-started.sh"
mkdir -p "$HOME/relay"
cd "$HOME/relay"
archive=actions-runner-osx-arm64-2.339.1.tar.gz
curl -fsSL --retry 3 --retry-all-errors "https://github.com/actions/runner/releases/download/v2.339.1/$archive" -o "$archive"
echo "7858ee3f0b31047857e4d2a5ab1858ac57dc585152033cc3c806434376826962  $archive" | shasum -a 256 -c -
tar -xzf "$archive"
./bin/Runner.Listener --version
