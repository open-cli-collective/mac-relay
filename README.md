# Mac Relay

Offer one disposable Apple Silicon Mac to GitHub Actions from your menu bar.
The first supported build is Retune's unsigned macOS 15 arm64 bundle.
Release signing stays on GitHub. No local Linux workers are involved.

## Run on a Mac

Use an Apple Silicon host with Swift 6, Command Line Tools, Homebrew and the
GitHub CLI. Budget 6 cores, 12 GiB RAM, and space for a macOS image and a build.
Review the base image and its license before use. The sample pins the macOS 15.7.7 image used for the pilot. Refresh the
image and runner checksum as upstream security updates become available.

```sh
brew install openai/tools/tart
tart clone ghcr.io/cirruslabs/macos-sequoia-base@sha256:9221c8e58f8c16d20571fd17ea6ede7655cfb0256a9a5efc947bf81280949738 mac-relay-base
gh auth status
./build.sh
open ".build/Mac Relay.app"
```

The app launches paused. Click the circle in the menu bar and choose
**Enable runner**. Wait for **Ready** before pushing. **Finish job and pause**
withdraws the idle signal and lets a job finish. Allow about two minutes for
an idle worker to shut down, including a grace period for work already routed.
Quit follows the same drain path. The app requests wakefulness during builds,
but closing the lid or losing connectivity can still interrupt a job.

The host uses the signed-in `gh` identity to read the runner group, create
and remove ephemeral organization runners, and set a repository Actions
variable. Use a dedicated identity with organization self-hosted runners
write and repository variables write access where possible. The guest gets
a single-use registration over stdin. No host directories are shared.
Logs are in `~/Library/Application Support/Mac Relay/relay.log`.

## Pilot configuration

The menu app defaults to `open-cli-collective/Retune`, runner group 3, and
`.github/workflows/ci.yml@refs/heads/main`. For a different installation,
create a dedicated group scoped to exactly one repository and that workflow
on main. Only allow public repositories if you accept the risk of running
their trusted main-branch code on your network. The host checks both restrictions
before registration. A workflow condition alone is insufficient isolation.

For a single job from Terminal, use the numeric group ID for your organization.

```sh
python3 relay.py --repo OWNER/REPO --group 3 --once
```

Use the reusable workflow as a prerequisite of the macOS job. Pin the selector
to a reviewed commit. Only the host needs organization permissions.

```yaml
jobs:
  select-macos:
    permissions: {}
    uses: open-cli-collective/mac-relay/.github/workflows/select.yml@f8239d6d603d7b87073164709e3ce12ab71215d9
    with:
      heartbeat: ${{ vars.MAC_RELAY_READY_AT || '' }}
  bundle:
    needs: select-macos
    if: ${{ !cancelled() }}
    runs-on: ${{ needs.select-macos.outputs.runner == 'mac-relay-sequoia' && 'mac-relay-sequoia' || 'macos-15' }}
    steps:
      - run: sw_vers
```

## Lifecycle and limits

A fresh Tart clone boots with clipboard and audio disabled. Guest firewall
rules restrict local destinations and inbound traffic. These are defense in
depth only. An administrator inside the guest can change its firewall.
Use trusted builds only. Keep untrusted PRs and signing secrets off the VM.

The controller verifies the runner archive checksum and registers a new JIT
runner. Every 30 seconds while idle it writes a Unix timestamp to
`MAC_RELAY_READY_AT`. Busy and paused workers clear the signal. PRs, missing
or malformed values, and signals at least 90 seconds old select hosted macOS.
When the job ends the controller discards the VM and starts a new one.

Routing is a snapshot. Concurrent pushes can see the same idle signal, and
GitHub cannot redirect an already queued job if the Mac goes offline.
Re-enable the app to serve queued jobs or cancel and rerun after expiry.
Use one controller per repository. If the host crashes, inspect `tart list`
and remove any abandoned `mac-relay-<random suffix>` clones after confirming
no build is active. Keep `mac-relay-base` pristine.

## Development

```sh
python3 -m unittest discover -s tests
shellcheck build.sh guest.sh
actionlint
./build.sh
```
