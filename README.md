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
gh auth status
"/Applications/Mac Relay.app/Contents/Resources/image.sh"
open -a "Mac Relay"
```

`image.sh` builds `mac-relay-base` from the pinned upstream image and adds the
tools jobs share, currently Chrome. It prepares a clone the way the runner does,
renders a page in Chrome, then replaces the old image. A failed build leaves the old
image in place. It also gives the VM a 100 GB disk, up from 50 GB. That uses space on your
Mac only as a job fills it, until the VM is deleted. Run it again to refresh Chrome, even while the runner is on. A Mac can
run two macOS VMs at once, so the build uses the second slot. To move to a
newer upstream image, review it and update the digest in `image.sh`, or pass
one as an argument to try it.

### Block access to your network

The VM's own firewall blocks private networks, but a job is an administrator in
the VM and can turn it off. [Softnet](https://github.com/openai/softnet), installed
with Tart, enforces the same limits on the host. It needs root to start and drops
that privilege once the network is up:

```sh
softnet=$(readlink -f /opt/homebrew/bin/softnet)
sudo chown root "$softnet"
sudo chmod u+s "$softnet"
```

Upgrading Softnet clears this. The status then reads **Softnet off**, the runner
keeps working with the VM's firewall alone, and you need to run the commands again.

### Turn it on

Click the dot in the menu bar and choose
**Enable runner**. Wait for **Ready** before pushing. **Finish job and pause**
withdraws the idle signal and lets a job finish. Allow about two minutes for
an idle worker to shut down, including a grace period for work already routed.
Quit follows the same drain path. Choose
**Open at login** to start the app after a restart. It resumes if the runner was on when
the app last closed, and stays paused if you paused it. The app requests wakefulness during builds,
but closing the lid or losing connectivity can still interrupt a job.

The host uses the signed-in `gh` identity for organization runner management and
the organization Actions variable `MAC_RELAY_ONLINE_AT`. The guest gets a
single-use registration over stdin. No host directories are shared.
The dot in the menu bar shows the state:

| Dot | Meaning |
| --- | --- |
| Green | Online and waiting for jobs |
| Pulsing green | Running a job or starting a VM |
| Pulsing yellow | Finishing a job, then pausing |
| Yellow | Paused, or the Mac was asleep |
| Red | Should be online but is not. Open the log. |

### Watch it from other programs

Anything that pulses the dot loads the Mac, which skews performance measurements. A Darwin
notification says when that is the case, 1 for busy and 0 for idle:

```sh
notifyutil -g org.open-cli-collective.mac-relay.busy  # Read it now
notifyutil -1 org.open-cli-collective.mac-relay.busy  # Wait for the next change
```

It says 0 when the app is not running. A job can start at any time, so check again after
measuring, or pause the runner first. Each event, such as a job's steps and result, also goes to
the macOS log:

```sh
log stream --predicate 'subsystem == "org.open-cli-collective.mac-relay"'
log show --last 1h --predicate 'subsystem == "org.open-cli-collective.mac-relay"'
```

Logs are in `~/Library/Application Support/Mac Relay/relay.log`. Enabling the runner
starts a new log and keeps the last five as `relay.1.log` (newest) to `relay.5.log`. Each line starts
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
When the Mac goes to sleep, an idle runner leaves GitHub first, and jobs run on hosted
macOS until the Mac has been awake for 30 seconds. A job already running when you close the
lid usually fails. Pause first and wait for it to finish. With an external display, the Mac
can stay awake with the lid closed, and the runner keeps working.

After a crash, the next start removes abandoned `mac-relay-<suffix>` clones. It leaves
one that is still running a job and checks again before the next VM.
Only change `mac-relay-base` to add shared tools, and never run jobs in it.

## Apple Silicon releases

The app is built with Swift for arm64 only, targeting macOS 13 or later.
Install Command Line Tools, Tart and GitHub CLI on the host. The app includes
its Python controller, which uses only the standard library. There is no pip
install or bundled Python interpreter.

For a local packaging check, run `./build.sh 0.1.0` and `bash package.sh`.
The ad-hoc signed test ZIP and SHA-256 file are under `.build/dist`.
The package check extracts the ZIP, verifies the signature and requires an
arm64-only executable and the helper scripts.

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
shellcheck build.sh package.sh guest.sh image.sh
actionlint
./build.sh
```
