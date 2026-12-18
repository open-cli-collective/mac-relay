"""One idle macOS VM, one Actions job, then discard the entire VM."""
import argparse
import fcntl
import json
from pathlib import Path
import signal
import subprocess as sp
import sys
import time
import uuid

HERE = Path(__file__).resolve().parent
HOME = Path.home() / "Library/Application Support/Mac Relay"
LABEL = "mac-relay-sequoia"
VARIABLE = "MAC_RELAY_READY_AT"
stopping = False


def stop(*_):
    global stopping
    stopping = True


def report(message):
    print(message, flush=True)
    tmp = HOME / "status.tmp"
    tmp.write_text(message)
    tmp.replace(HOME / "status")


def command(*args, data=None, timeout=60):
    return sp.run(args, input=data, stdout=sp.PIPE, timeout=timeout, check=True).stdout


def api(endpoint, payload=None):
    args = ["gh", "api", endpoint]
    if payload is not None:
        args.extend(["--input", "-"])
    return json.loads(command(*args, data=json.dumps(payload).encode() if payload else None, timeout=20))


def publish(repo, value):
    command("gh", "variable", "set", VARIABLE, "-R", repo, "--body", str(value), timeout=20)


def check_group(repo, group, branch="main"):
    org = repo.split("/")[0]
    endpoint = f"orgs/{org}/actions/runner-groups/{group}"
    policy = api(endpoint)
    expected = f"{repo}/.github/workflows/ci.yml@refs/heads/{branch}"
    if (policy["visibility"] != "selected" or not policy["restricted_to_workflows"]
            or policy["selected_workflows"] != [expected]
            or [r["full_name"] for r in api(endpoint + "/repositories")["repositories"]] != [repo]):
        raise RuntimeError("Runner group must allow only the configured repository and CI branch")


def boot(vm):
    command("tart", "clone", "mac-relay-base", vm, timeout=180)
    try:
        command("tart", "set", vm, "--cpu", "6", "--memory", "12288")
        proc = sp.Popen(["tart", "run", "--no-graphics", "--no-clipboard", "--no-audio", vm])
    except BaseException:
        sp.run(["tart", "delete", vm])
        raise
    try:
        for _ in range(90):
            if proc.poll() is not None:
                raise RuntimeError("VM stopped during startup")
            if stopping:
                return proc
            try:
                if sp.run(["tart", "exec", vm, "/usr/bin/true"], timeout=5,
                          stderr=sp.DEVNULL).returncode == 0:
                    return proc
            except sp.TimeoutExpired:
                pass
            time.sleep(2)
        raise RuntimeError("Guest agent did not start")
    except BaseException:
        proc.terminate()
        proc.wait(timeout=30)
        sp.run(["tart", "delete", vm])
        raise


def serve(repo, runner_id, listener):
    endpoint = f"orgs/{repo.split('/')[0]}/actions/runners/{runner_id}"
    advertised = False
    assigned = False
    next_update = 0
    deadline = None
    last_online = time.monotonic()
    while listener.poll() is None:
        if stopping and deadline is None:
            deadline = time.monotonic() + 100
            report("Pausing · finishing assigned work")
        try:
            runner = api(endpoint)
            online = runner["status"] == "online"
            busy = runner["busy"]
            if online:
                last_online = time.monotonic()
            elif time.monotonic() - last_online > 180 and not busy:
                raise RuntimeError("Runner lost connection")
            # A one-job runner can briefly show idle again during deregistration.
            assigned = assigned or busy
            if online and not assigned and not stopping:
                if time.monotonic() >= next_update:
                    publish(repo, int(time.time()))
                    advertised = True
                    next_update = time.monotonic() + 30
                    report("Ready · macOS 15 arm64")
            elif advertised:
                publish(repo, 0)
                advertised = False
                next_update = 0
            if busy:
                report("Finishing job" if stopping else "Building · " + repo)
            if deadline and time.monotonic() >= deadline and not busy:
                return
        except (sp.CalledProcessError, sp.TimeoutExpired):
            # An expired heartbeat routes new work to hosted macOS. Never
            # tear down a possibly busy VM just because the API is unavailable.
            report("Reconnecting to GitHub")
        try:
            listener.wait(timeout=10)
        except sp.TimeoutExpired:
            pass
    if listener.returncode:
        raise RuntimeError(f"Guest runner exited with status {listener.returncode}")


def cycle(repo, group, branch):
    vm = "mac-relay-" + uuid.uuid4().hex[:12]
    host = listener = runner_id = None
    endpoint = f"orgs/{repo.split('/')[0]}/actions/runners"
    report("Starting disposable Mac")
    try:
        host = boot(vm)
        if stopping:
            return
        report("Preparing macOS tools")
        command("tart", "exec", vm, "/bin/bash", "-c",
                (HERE / "guest.sh").read_text(), timeout=600)
        if stopping:
            return
        check_group(repo, group, branch)
        report("Connecting to GitHub")
        jit = api(endpoint + "/generate-jitconfig", {
            "name": vm, "runner_group_id": group,
            "labels": ["self-hosted", "macOS", "ARM64", LABEL],
            "work_folder": "_work",
        })
        runner_id = jit["runner"]["id"]
        guest = ('export PATH="/opt/homebrew/bin:$HOME/.cargo/bin:$PATH"; '
                 'cd "$HOME/relay" && read -r config && exec ./run.sh --jitconfig "$config"')
        listener = sp.Popen(["tart", "exec", "-i", vm, "/bin/bash", "-c", guest],
                            stdin=sp.PIPE, stdout=sp.DEVNULL)
        with listener.stdin:
            listener.stdin.write(jit["encoded_jit_config"].encode() + b"\n")
        serve(repo, runner_id, listener)
    finally:
        try:
            publish(repo, 0)
        except sp.SubprocessError:
            report("Waiting for heartbeat expiry")
        if runner_id:
            try:
                sp.run(["gh", "api", "-X", "DELETE", f"{endpoint}/{runner_id}"],
                       stdout=sp.DEVNULL, stderr=sp.DEVNULL, timeout=20)
            except sp.TimeoutExpired:
                report("Runner removal timed out")
        if host:
            if host.poll() is None:
                sp.run(["tart", "stop", "--timeout", "8", vm])
                host.wait(timeout=30)
            sp.run(["tart", "delete", vm], check=True)
        if listener:
            listener.wait(timeout=30)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", default="open-cli-collective/Retune")
    parser.add_argument("--group", default=3, type=int)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (HOME / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        check_group(args.repo, args.group, args.branch)
        publish(args.repo, 0)
        while not stopping:
            cycle(args.repo, args.group, args.branch)
            if args.once:
                break
        report("Paused")


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
