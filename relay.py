"""One idle macOS VM, one Actions job, then discard the entire VM."""

import argparse
import contextlib
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess as sp
import sys
import threading
import time
import uuid

HERE = Path(__file__).resolve().parent
HOME = Path.home() / "Library/Application Support/Mac Relay"
LABEL = "mac-relay-sequoia"
VARIABLE = "MAC_RELAY_ONLINE_AT"
ORG = "open-cli-collective"
# GitHub enforces the exact revisions. The group may only name these files.
WORKFLOWS = {
    f"{ORG}/Retune/.github/workflows/release-jobs.yml",
    f"{ORG}/.github/.github/workflows/release.yml",
    f"{ORG}/mac-relay/.github/workflows/build.yml",
}
# About 45 minutes of consecutive failures before giving up.
RETRY_DELAYS = (30, 60, 120, 240, 480, 900, 900)
# Time online that shows a runner works, so earlier failures no longer count.
HEALTHY_SECONDS = 1800
stopping = False
online_since = None


class FatalError(RuntimeError):
    """A failure that retrying cannot fix or could make worse."""


def stamp(source, target):
    with open(source, "rb") as lines, open(target, "wb", buffering=0) as log:
        for line in lines:
            if line.strip():
                now = datetime.now().isoformat(timespec="seconds")
                log.write(f"{now} ".encode() + line.rstrip(b"\r\n") + b"\n")


@contextlib.contextmanager
def timestamped():
    """Prefix every line of output, including from child processes, with local time."""
    sys.stdout.flush()
    sys.stderr.flush()
    saved = os.dup(1), os.dup(2)
    source, sink = os.pipe()
    writer = threading.Thread(target=stamp, args=(source, os.dup(1)), daemon=True)
    writer.start()
    os.dup2(sink, 1)
    os.dup2(sink, 2)
    os.close(sink)
    try:
        yield
    finally:
        sys.stdout.flush()
        sys.stderr.flush()
        for number, original in enumerate(saved, 1):
            os.dup2(original, number)
            os.close(original)
        # A child that outlives us could hold the pipe open.
        writer.join(timeout=5)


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
    return json.loads(
        command(
            *args, data=json.dumps(payload).encode() if payload else None, timeout=20
        )
    )


def describe(exc):
    # Subprocess errors otherwise print whole commands, including guest.sh.
    if isinstance(exc, sp.CalledProcessError):
        return f"{' '.join(exc.cmd[:3])} exited with status {exc.returncode}"
    if isinstance(exc, sp.TimeoutExpired):
        return f"{' '.join(exc.cmd[:3])} timed out"
    return f"{type(exc).__name__}: {exc}"


def publish(value):
    command(
        "gh",
        "variable",
        "set",
        VARIABLE,
        "--org",
        ORG,
        "--visibility",
        "all",
        "--body",
        str(value),
        timeout=20,
    )


def allowed(workflow):
    path, _, revision = workflow.rpartition("@")
    return path in WORKFLOWS and re.fullmatch(r"[0-9a-f]{40}", revision) is not None


def check_group(group):
    policy = api(f"orgs/{ORG}/actions/runner-groups/{group}")
    if (
        policy["visibility"] != "selected"
        or not policy["restricted_to_workflows"]
        or not policy["selected_workflows"]
        or not all(map(allowed, policy["selected_workflows"]))
    ):
        raise FatalError(
            "Unexpected runner access policy. Check the pinned workflows."
        )


def discard(vm, host):
    # Retrying past a VM that will not go away would accumulate running VMs.
    try:
        if host.poll() is None:
            sp.run(["tart", "stop", "--timeout", "8", vm])
            host.terminate()
            host.wait(timeout=30)
        sp.run(["tart", "delete", vm], check=True)
    except (OSError, sp.SubprocessError) as exc:
        raise FatalError(f"Could not remove {vm}: {describe(exc)}") from exc


def boot(vm):
    command("tart", "clone", "mac-relay-base", vm, timeout=180)
    try:
        command("tart", "set", vm, "--cpu", "6", "--memory", "12288")
        proc = sp.Popen(
            ["tart", "run", "--no-graphics", "--no-clipboard", "--no-audio", vm]
        )
    except BaseException:
        sp.run(["tart", "delete", vm])
        raise
    try:
        for _ in range(90):
            if proc.poll() is not None:
                raise RuntimeError("VM stopped during startup")
            try:
                if (
                    sp.run(
                        ["tart", "exec", vm, "/usr/bin/true"],
                        timeout=5,
                        stderr=sp.DEVNULL,
                    ).returncode
                    == 0
                ):
                    return proc
            except sp.TimeoutExpired:
                pass
            time.sleep(2)
        raise RuntimeError("Guest agent did not start")
    except BaseException:
        discard(vm, proc)
        raise


def serve(runner_id, listener):
    global online_since
    endpoint = f"orgs/{ORG}/actions/runners/{runner_id}"
    advertised = False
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
            # The heartbeat represents the supervisor, including a busy VM.
            # Additional jobs queue for a new one-job registration.
            if online and not stopping:
                if time.monotonic() >= next_update:
                    publish(int(time.time()))
                    advertised = True
                    if online_since is None:
                        online_since = time.monotonic()
                    next_update = time.monotonic() + 30
                report("Building · " + ORG if busy else "Ready · macOS 15 arm64")
            elif advertised or stopping:
                if advertised or next_update == 0:
                    publish(0)
                    advertised = False
                    next_update = -1
                if busy:
                    report("Finishing job")
            if deadline and time.monotonic() >= deadline and online and not busy:
                return False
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
    return True


def cycle(group):
    vm = "mac-relay-" + uuid.uuid4().hex[:12]
    host = listener = runner_id = None
    endpoint = f"orgs/{ORG}/actions/runners"
    report("Starting disposable Mac")
    try:
        host = boot(vm)
        report("Preparing macOS tools")
        command(
            "tart",
            "exec",
            vm,
            "/bin/bash",
            "-c",
            (HERE / "guest.sh").read_text(),
            timeout=600,
        )
        check_group(group)
        report("Connecting to GitHub")
        jit = api(
            endpoint + "/generate-jitconfig",
            {
                "name": vm,
                "runner_group_id": group,
                "labels": ["self-hosted", "macOS", "ARM64", LABEL],
                "work_folder": "_work",
            },
        )
        runner_id = jit["runner"]["id"]
        guest = (
            'export PATH="/opt/homebrew/bin:$HOME/.cargo/bin:$PATH"; '
            'cd "$HOME/relay" && read -r config && exec ./run.sh --jitconfig "$config"'
        )
        listener = sp.Popen(
            ["tart", "exec", "-i", vm, "/bin/bash", "-c", guest],
            stdin=sp.PIPE,
            stdout=sp.DEVNULL,
        )
        with listener.stdin:
            listener.stdin.write(jit["encoded_jit_config"].encode() + b"\n")
        return serve(runner_id, listener)
    finally:
        if runner_id:
            try:
                sp.run(
                    ["gh", "api", "-X", "DELETE", f"{endpoint}/{runner_id}"],
                    stdout=sp.DEVNULL,
                    stderr=sp.DEVNULL,
                    timeout=20,
                )
            except sp.TimeoutExpired:
                report("Runner removal timed out")
        if host:
            discard(vm, host)
        if listener:
            listener.wait(timeout=30)


def withdraw():
    # Best effort. Selectors ignore a heartbeat after 90 seconds anyway.
    try:
        publish(0)
    except (OSError, sp.SubprocessError) as exc:
        print("Could not withdraw heartbeat: " + describe(exc), flush=True)


def pause_before_retry(seconds):
    deadline = time.monotonic() + seconds
    while not stopping and time.monotonic() < deadline:
        time.sleep(1)


def supervise(group, once=False):
    global online_since
    failures = 0
    withdraw()
    try:
        while True:
            online_since = None
            try:
                check_group(group)
                completed = cycle(group)
            except FatalError:
                raise
            except Exception as exc:
                healthy = (
                    online_since is not None
                    and time.monotonic() - online_since >= HEALTHY_SECONDS
                )
                failures = 1 if healthy else failures + 1
                if once or stopping or failures > len(RETRY_DELAYS):
                    raise
                withdraw()
                delay = RETRY_DELAYS[failures - 1]
                print(describe(exc), flush=True)
                report(f"Retrying in {delay} seconds")
                pause_before_retry(delay)
                if stopping:
                    return
                continue
            failures = 0
            if once or not completed:
                return
            # On pause, serve already-routed jobs until a fresh VM is idle.
            if stopping:
                withdraw()
    finally:
        withdraw()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", default=3, type=int)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (HOME / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        signal.signal(signal.SIGINT, stop)
        signal.signal(signal.SIGTERM, stop)
        supervise(args.group, args.once)
        report("Paused")


if __name__ == "__main__":
    with timestamped():
        try:
            main()
        except Exception as exc:
            print(
                exc if isinstance(exc, FatalError) else describe(exc), file=sys.stderr
            )
            sys.exit(1)
