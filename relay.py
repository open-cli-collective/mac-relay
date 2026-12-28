"""One idle macOS VM, one Actions job, then discard the entire VM."""

import argparse
import contextlib
import ctypes
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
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
LEFTOVER = re.compile(r"mac-relay-[0-9a-f]{12}")
# Beyond Softnet's default ban on private addresses, only DNS may reach this Mac.
SOFTNET = (
    "--net-softnet",
    "--net-softnet-block=@host",
    "--net-softnet-allow=out proto udp @host port 53,out proto tcp @host port 53",
)
STAMPED = re.compile(rb"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d - ")
stopping = False
sleeping = False
online_since = None
last_report = None
followers = []


# A Darwin notification that any process can read or wait for. Its state is 1
# during heavy work: a VM starting or a job running.
SIGNAL = b"org.open-cli-collective.mac-relay.busy"
BUSY = ("Starting", "Preparing", "Connecting", "Building", "Finishing")
signal_token = None
ASLEEP = "Asleep · jobs run on GitHub"


class Asleep(Exception):
    """The Mac is going to sleep and no job is running."""


class FatalError(RuntimeError):
    """A failure that retrying cannot fix or could make worse."""


def stamp(source, target):
    with open(source, "rb") as lines, open(target, "wb", buffering=0) as log:
        for line in lines:
            if not line.strip():
                continue
            line = line.rstrip(b"\r\n")
            # Build steps carry the time GitHub recorded for them.
            if not STAMPED.match(line):
                now = datetime.now().isoformat(timespec="seconds")
                line = f"{now} - ".encode() + line
            log.write(line + b"\n")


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


def sleep_soon(*_):
    global sleeping
    sleeping = True


def awake():
    """False in the short background wakes of a sleeping Mac, when the display is off."""
    try:
        state = command("pmset", "-g", "systemstate", timeout=5)
    except (OSError, sp.SubprocessError):
        return True
    return b"Capabilities" not in state or b"Graphics" in state


def announce(busy):
    """Tell other processes, for example ones that measure performance."""
    global signal_token
    if sys.platform != "darwin":
        return
    lib = ctypes.CDLL(None)
    if signal_token is None:
        signal_token = ctypes.c_int()
        lib.notify_register_check(SIGNAL, ctypes.byref(signal_token))
    old = ctypes.c_uint64()
    lib.notify_get_state(signal_token, ctypes.byref(old))
    if old.value != busy:
        lib.notify_set_state(signal_token, ctypes.c_uint64(busy))
        lib.notify_post(SIGNAL)


def report(message):
    global last_report
    # A job goes on while GitHub is unreachable.
    if not message.startswith("Reconnecting"):
        announce(message.startswith(BUSY))
    # Builds are logged step by step. The status file still needs every update.
    if message != last_report and not message.startswith("Building"):
        print(message, flush=True)
    last_report = message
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


def isolation():
    """Filter the VM's traffic on this Mac, where a job cannot change the rules."""
    path = shutil.which("softnet")
    if path:
        info = os.stat(path)
        if info.st_uid == 0 and info.st_mode & stat.S_ISUID:
            return SOFTNET
    return ()


def release(name):
    """Unregister a leftover runner. GitHub refuses while it is running a job."""
    endpoint = f"orgs/{ORG}/actions/runners"
    for runner in api(f"{endpoint}?name={name}")["runners"]:
        if runner["name"] != name:
            continue
        try:
            command("gh", "api", "-X", "DELETE", f"{endpoint}/{runner['id']}")
        except sp.CalledProcessError:
            if api(f"{endpoint}/{runner['id']}")["busy"]:
                return False
            raise
    return True


def sweep():
    """Remove VMs left by a crash. The lock means no other supervisor owns them."""
    for vm in json.loads(command("tart", "list", "--source", "local", "--format", "json")):
        name = vm["Name"]
        if not LEFTOVER.fullmatch(name):
            continue
        if not release(name):
            print(f"Leaving {name} to finish its job", flush=True)
            continue
        print(f"Removing leftover {name}", flush=True)
        try:
            if vm["Running"]:
                command("tart", "stop", "--timeout", "8", name)
            command("tart", "delete", name)
        except (OSError, sp.SubprocessError) as exc:
            raise FatalError(f"Could not remove {name}: {describe(exc)}") from exc


def boot(vm, network=()):
    command("tart", "clone", "mac-relay-base", vm, timeout=180)
    try:
        command("tart", "set", vm, "--cpu", "6", "--memory", "12288")
        proc = sp.Popen(
            [
                "tart",
                "run",
                "--no-graphics",
                "--no-clipboard",
                "--no-audio",
                *network,
                vm,
            ]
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


def when(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


class JobLog:
    """Log the steps of a VM's job without delaying the runner."""

    def __init__(self, vm):
        self.vm = vm
        self.run = self.job = self.label = None
        self.started = set()
        self.finished = set()
        self.reported = False
        self.ended = threading.Event()

    def start(self):
        if self.run:
            return
        try:
            data = command(
                "tart",
                "exec",
                self.vm,
                "/bin/bash",
                "-c",
                'cat "$HOME/relay-job" 2>/dev/null',
                timeout=5,
            ).decode()
        except (OSError, sp.SubprocessError):
            return  # The hook has not run yet. The next poll tries again.
        match = re.fullmatch(rf"({ORG}/[\w.-]+) (\d+) (\d+)\n", data, re.ASCII)
        if not match:
            return
        self.run = match.groups()
        thread = threading.Thread(target=self.follow, daemon=True)
        followers[:] = [t for t in followers if t.is_alive()] + [thread]
        thread.start()

    def follow(self):
        deadline = None
        error = "GitHub did not report completion"
        while True:
            try:
                if self.update():
                    return
            except Exception as exc:
                error = describe(exc)
            if self.ended.is_set():
                deadline = deadline or time.monotonic() + 60
                if time.monotonic() >= deadline:
                    name = self.label or " ".join(self.run)
                    print(f"Lost track of {name}: {error}", flush=True)
                    return
                time.sleep(3)
            else:
                self.ended.wait(10)

    def update(self):
        repository, run, attempt = self.run
        if self.job is None:
            jobs = api(
                f"repos/{repository}/actions/runs/{run}/attempts/{attempt}/jobs"
                "?per_page=100"
            )["jobs"]
            job = next((j for j in jobs if j["runner_name"] == self.vm), None)
            if job is None:
                return False
            pulls = api(f"repos/{repository}/actions/runs/{run}")["pull_requests"]
            pull = f" PR#{pulls[0]['number']}" if pulls else ""
            self.label = (
                f"{repository} {job['head_branch']}{pull} {job['head_sha'][:7]} "
                f"[{job['workflow_name']}: {job['name']}] {job['html_url']}"
            )
            self.job = job["id"]
        else:
            job = api(f"repos/{repository}/actions/jobs/{self.job}")
        self.log(job["steps"])
        if job["status"] != "completed":
            return False
        if not self.reported:
            self.reported = True
            took = when(job["completed_at"]) - when(job["started_at"])
            seconds = round(took.total_seconds())
            print(f"Finished job {self.label} {job['conclusion']} {seconds}s", flush=True)
        return True

    def log(self, steps):
        events = []
        for step in steps:
            number = step["number"]
            if step["conclusion"] == "skipped" or not step["started_at"]:
                continue
            begin = when(step["started_at"])
            if number not in self.started:
                self.started.add(number)
                events.append((begin, number, 0, "Started", step["name"]))
            if step["completed_at"] and number not in self.finished:
                self.finished.add(number)
                end = when(step["completed_at"])
                duration = round((end - begin).total_seconds() * 1000)
                result = f"{step['name']} {step['conclusion']} {duration}ms"
                events.append((end, number, 1, "Finished", result))
        # Step times have whole seconds, so steps sharing one keep their order.
        for at, _, _, verb, detail in sorted(events, key=lambda e: (e[0], e[1], e[2])):
            local = at.astimezone().replace(tzinfo=None).isoformat(timespec="seconds")
            line = " ".join(f"{verb} building {self.label} {detail}".split())
            print(f"{local} - {line}\n", end="", flush=True)


def serve(runner_id, listener, job, ready="Ready · macOS 15 arm64"):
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
            asleep = sleeping or not awake()
            if busy:
                job.start()
            elif asleep and not stopping:
                publish(0)
                advertised = False
                next_update = 0
                # False if a job arrived in the meantime.
                if release(runner["name"]):
                    report(ASLEEP)
                    raise Asleep
            if online:
                last_online = time.monotonic()
            elif time.monotonic() - last_online > 180 and not busy:
                raise RuntimeError("Runner lost connection")
            # The heartbeat represents the supervisor, including a busy VM.
            # Additional jobs queue for a new one-job registration.
            if online and not stopping and not asleep:
                if time.monotonic() >= next_update:
                    publish(int(time.time()))
                    advertised = True
                    if online_since is None:
                        online_since = time.monotonic()
                    next_update = time.monotonic() + 30
                report("Building · " + ORG if busy else ready)
            elif advertised or stopping or asleep:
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
        for _ in range(10):
            try:
                listener.wait(timeout=1)
                break
            except sp.TimeoutExpired:
                if sleeping and not busy:
                    break
    if listener.returncode:
        raise RuntimeError(f"Guest runner exited with status {listener.returncode}")
    return True


def cycle(group):
    vm = "mac-relay-" + uuid.uuid4().hex[:12]
    host = listener = runner_id = None
    job = JobLog(vm)
    endpoint = f"orgs/{ORG}/actions/runners"
    network = isolation()
    ready = "Ready · macOS 15 arm64"
    if not network:
        ready += " · Softnet off"
        print("Softnet is not set up. Only the VM's own firewall is active.", flush=True)
    sweep()
    if sleeping or not awake():
        raise Asleep
    report("Starting disposable Mac")
    try:
        host = boot(vm, network)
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
        if sleeping or not awake():
            raise Asleep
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
            'export ACTIONS_RUNNER_HOOK_JOB_STARTED="$HOME/relay-job-started.sh"; '
            'cd "$HOME/relay" && read -r config && exec ./run.sh --jitconfig "$config"'
        )
        listener = sp.Popen(
            ["tart", "exec", "-i", vm, "/bin/bash", "-c", guest],
            stdin=sp.PIPE,
            stdout=sp.DEVNULL,
        )
        with listener.stdin:
            listener.stdin.write(jit["encoded_jit_config"].encode() + b"\n")
        completed = serve(runner_id, listener, job, ready)
        if completed:
            job.start()  # A short job can finish between polls.
        return completed
    finally:
        job.ended.set()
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


def wait_until_awake():
    """Return once the Mac has stayed awake for 30 seconds, or on pause."""
    global sleeping
    steady = 0
    while steady < 15 and not stopping:
        steady = 0 if sleeping or not awake() else steady + 1
        sleeping = False
        time.sleep(2)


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
                # Sleep also breaks a VM that is starting. Neither is a failure.
                if isinstance(exc, Asleep) or not awake():
                    withdraw()
                    report(ASLEEP)
                    wait_until_awake()
                    if once or stopping:
                        return
                    continue
                healthy = (
                    online_since is not None
                    and time.monotonic() - online_since >= HEALTHY_SECONDS
                )
                failures = 1 if healthy else failures + 1
                if stopping and not once:
                    # Paused is what was asked for, also if the last VM failed.
                    print(describe(exc), flush=True)
                    return
                if once or failures > len(RETRY_DELAYS):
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


def watch_parent(parent):
    # Without the app there is no way to pause, so finish assigned work and stop.
    while os.getppid() == parent:
        time.sleep(2)
    stop()


def acquire(lock):
    """Wait for an earlier supervisor to finish. False if paused first."""
    while not stopping:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except BlockingIOError:
            report("Waiting for the previous runner to finish")
            time.sleep(2)
    return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--group", default=3, type=int)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGUSR1, sleep_soon)
    threading.Thread(target=watch_parent, args=(os.getppid(),), daemon=True).start()
    with (HOME / "lock").open("w") as lock:
        if not acquire(lock):
            return
        try:
            supervise(args.group, args.once)
        finally:
            announce(False)
            for thread in followers:
                thread.join(timeout=15)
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
