# Mac Relay

Offer one disposable Apple Silicon Mac to GitHub Actions from your menu bar.
The Open CLI Collective uses a shared supervisor and a new macOS 15 VM
for each job. No local Linux or Windows workers are involved.

## Run on a Mac

Use an Apple Silicon host with Command Line Tools, Homebrew and the
GitHub CLI. Budget 6 cores, 12 GiB RAM, and space for a macOS image and a build.
Review the base image and its license before use. The sample pins the macOS 15.7.7 image used for the pilot. Refresh the
image and runner checksum as upstream security updates become available.

```sh
brew install --cask open-cli-collective/tap/mac-relay
brew install openai/tools/tart
tart clone ghcr.io/cirruslabs/macos-sequoia-base@sha256:9221c8e58f8c16d20571fd17ea6ede7655cfb0256a9a5efc947bf81280949738 mac-relay-base
gh auth status
open -a "Mac Relay"
```

Jobs only have the tools in `mac-relay-base`. Some repositories test with Chrome,
which the upstream image lacks. Install it once, before enabling the runner:

```sh
tart run --no-graphics mac-relay-base &
tart exec mac-relay-base /opt/homebrew/bin/brew install --cask google-chrome
tart exec mac-relay-base /bin/bash -c 'sync; sudo -n /sbin/shutdown -h now'
```

Wait a few seconds after the first command for the VM to start. To change the image
later, clone it, update and test the clone, then swap the two with `tart rename`.
Every job still gets a fresh clone. Repeat these steps after refreshing the upstream image.

The app launches paused. Click the circle in the menu bar and choose
**Enable runner**. Wait for **Ready** before pushing. **Finish job and pause**
withdraws the idle signal and lets a job finish. Allow about two minutes for
an idle worker to shut down, including a grace period for work already routed.
Quit follows the same drain path. The app requests wakefulness during builds,
but closing the lid or losing connectivity can still interrupt a job.

The host uses the signed-in `gh` identity for organization runner management and
the organization Actions variable `MAC_RELAY_ONLINE_AT`. The guest gets a
single-use registration over stdin. No host directories are shared.
Logs are in `~/Library/Application Support/Mac Relay/relay.log`. Each line starts
with the local time, such as `2026-12-22T05:29:32`. Each build step logs its start
and finish with the repository, branch, pull request, commit, job, Actions URL,
result and duration. These lines use GitHub's step times and can appear up to a
minute late. Steps inside a composite action are not listed separately.

Failures are retried with increasing delays for about 45 minutes, and the count
resets after a completed job or 30 minutes online. The app then stops and sends a notification.
A runner group policy it does not recognize, or a VM it cannot remove, stops it
immediately.

## Routing

The runner group allows selected repositories and immutable workflow revisions.
GitHub enforces the exact commits. `relay.py` lists the permitted workflow files
and refuses a group that names any other file or a revision that is not a full
commit SHA. A PR cannot request the local label directly.
The build workflow checks the original event and compares the PR head repository
with the base repository. It only accepts local work for matching PRs, pushes,
dispatches, releases, merge groups and schedules. Forks, missing source repositories,
`pull_request_target`, and other events use GitHub-hosted runners. To roll
out a reviewed revision of a listed file, update the group. No app release is needed.

Call this workflow from the consuming repository and define its steps in
`.github/actions/mac-relay/action.yml` as a composite action. The workflow
checks out the caller without persisting credentials. It supplies `task` and
`parameters` (a JSON string) to the composite. No runner credential is needed.

```yaml
jobs:
  mac:
    uses: open-cli-collective/mac-relay/.github/workflows/build.yml@a7b2aa268a019092782bf5559c5aa0e85e011e23
    with:
      task: build
      hosted: macos-15
```

The controller publishes an organization heartbeat every 30 seconds while a VM
is online, including during a job. Concurrent jobs queue for successive disposable
VMs. A missing, invalid or 90-second-old signal selects hosted macOS.
Pausing withdraws the signal and drains already-routed jobs before shutting down.
GitHub cannot redirect jobs already queued when a Mac unexpectedly goes offline.
Re-enable the app or cancel and rerun after expiry. Use one supervisor per group.

## Isolation

Each clone has clipboard and audio disabled. The guest installs firewall rules
before registration and verifies the runner archive checksum. An administrator
inside the VM can change guest firewall rules, so only run trusted repository
branches and protect release credentials with environment gates. A runner serves
one job. The controller deletes the clone after the job and boots a fresh clone.
After a host crash, inspect `tart list` for abandoned `mac-relay-<suffix>` clones.
Only change `mac-relay-base` to add shared tools, and never run jobs in it.

## Apple Silicon releases

The app is built with Swift for arm64 only, targeting macOS 13 or later.
Install Command Line Tools, Tart and GitHub CLI on the host. The app includes
its Python controller, which uses only the standard library. There is no pip
install or bundled Python interpreter.

For a local packaging check, run `./build.sh 0.1.0` and `bash package.sh`.
The ad-hoc signed test ZIP and SHA-256 file are under `.build/dist`.
The package check extracts the ZIP, verifies the signature and requires an
arm64-only executable and both helper scripts.

A `vMAJOR.MINOR.PATCH` tag on a commit reachable from main triggers the
release workflow. The relay can compile the app. A GitHub-hosted Mac signs
and publishes only the ZIP and checksum to GitHub Releases, using the
`release` environment. The Homebrew job downloads the published ZIP and checksum,
compares both with the signing job digest, then updates the
[Mac Relay cask](https://github.com/open-cli-collective/homebrew-tap/blob/main/Casks/mac-relay.rb)
using `TAP_GITHUB_TOKEN`. For self-signed releases the cask removes quarantine
after Homebrew verifies the checksum. Notarized releases retain quarantine.

Signing requires `MACOS_CERT_P12` (base64), `MACOS_CERT_PASSWORD` and
`MACOS_CERT_LEAF_SHA` (certificate SHA-1). The default organization
certificate is self-signed. It does not confer Apple trust. To distribute
notarized builds, configure a Developer ID Application certificate and
its fingerprint in the release environment, set `MAC_RELAY_NOTARIZE=true`,
and supply `APPLE_API_KEY_P8_BASE64`, `APPLE_API_KEY_ID` and
`APPLE_API_ISSUER`. The workflow then requires an accepted submission
and a valid stapled ticket before publishing.

## Development

Building from source requires Swift 6.

```sh
python3 -m unittest discover -s tests
shellcheck build.sh package.sh guest.sh
actionlint
./build.sh
```
