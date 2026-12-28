import calendar
import contextlib
from datetime import datetime, timezone
import io
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import relay


GROUP = dict(
    visibility="selected",
    restricted_to_workflows=True,
    selected_workflows=[path + "@" + "a" * 40 for path in relay.WORKFLOWS],
)


def setUpModule():
    patcher = patch.object(relay, "awake", return_value=True)
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


class Controller(unittest.TestCase):
    def test_scope(self):
        for changes in [
            {},
            {"visibility": "all"},
            {"restricted_to_workflows": False},
            {"selected_workflows": []},
            {"selected_workflows": ["other@" + "a" * 40]},
            {"selected_workflows": GROUP["selected_workflows"] + ["other@" + "a" * 40]},
            {"selected_workflows": [min(relay.WORKFLOWS) + "@main"]},
            {"selected_workflows": [min(relay.WORKFLOWS) + "@refs/tags/v1"]},
            {"selected_workflows": [min(relay.WORKFLOWS)]},
        ]:
            with (
                self.subTest(policy=changes),
                patch.object(
                    relay,
                    "api",
                    side_effect=[
                        dict(GROUP, **changes),
                    ],
                ),
            ):
                if changes:
                    with self.assertRaises(relay.FatalError):
                        relay.check_group(3)
                else:
                    relay.check_group(3)

    @patch.object(relay, "report")
    @patch.object(relay, "publish")
    @patch.object(relay, "api")
    def test_available_between_jobs(self, api, publish, report):
        api.side_effect = [
            dict(status="offline", busy=False),
            dict(status="online", busy=False),
            dict(status="online", busy=True),
            dict(status="online", busy=False),
        ]
        listener = Mock(returncode=0)
        listener.poll.side_effect = [None, None, None, None, 0]
        relay.serve(42, listener, Mock())
        values = [call.args[0] for call in publish.call_args_list]
        self.assertEqual(len(values), 1)
        self.assertGreater(values[0], 0)

    @patch.object(relay, "stopping", True)
    @patch.object(relay, "report")
    @patch.object(relay, "publish")
    @patch.object(relay, "api", return_value=dict(status="online", busy=True))
    def test_pause_waits_for_job(self, api, publish, report):
        listener = Mock(returncode=0)
        listener.poll.side_effect = [None, None, 0]
        relay.serve(42, listener, Mock())
        self.assertEqual(listener.wait.call_count, 2)
        publish.assert_called_once_with(0)

    @patch.object(relay, "report")
    @patch.object(relay, "publish")
    @patch.object(relay, "release")
    @patch.object(relay, "awake", return_value=False)
    @patch.object(relay, "api")
    def test_sleep_takes_an_idle_runner_offline(
        self, api, awake, release, publish, report
    ):
        api.return_value = dict(name="vm", status="online", busy=False)
        listener = Mock()
        listener.poll.return_value = None
        # A job arrives before the first removal, so GitHub refuses it.
        release.side_effect = [False, True]
        with self.assertRaises(relay.Asleep):
            relay.serve(42, listener, Mock())
        self.assertEqual({c.args[0] for c in publish.call_args_list}, {0})
        self.assertEqual(release.call_count, 2)
        report.assert_called_with(relay.ASLEEP)

    @patch.object(relay, "report")
    @patch.object(relay, "publish")
    @patch.object(relay, "release")
    @patch.object(relay, "awake", return_value=False)
    @patch.object(relay, "api", return_value=dict(name="vm", status="online", busy=True))
    def test_sleep_keeps_a_running_job(self, api, awake, release, publish, report):
        listener = Mock(returncode=0)
        listener.poll.side_effect = [None, None, 0]
        self.assertTrue(relay.serve(42, listener, Mock()))
        release.assert_not_called()
        publish.assert_called_once_with(0)

    @patch.object(relay, "report")
    @patch.object(relay, "publish")
    @patch.object(relay, "sweep")
    @patch.object(relay, "boot")
    @patch.object(relay, "command", side_effect=subprocess.TimeoutExpired("guest", 1))
    @patch("subprocess.run")
    def test_disposes_failed_guest(self, run, command, boot, sweep, publish, report):
        boot.return_value.poll.return_value = None
        with self.assertRaises(subprocess.TimeoutExpired):
            relay.cycle(3)
        self.assertEqual([c.args[0][1] for c in run.call_args_list], ["stop", "delete"])

    @patch.object(relay, "api")
    def test_scope_allows_several_revisions(self, api):
        path = min(relay.WORKFLOWS)
        api.return_value = dict(
            GROUP,
            selected_workflows=GROUP["selected_workflows"] + [path + "@" + "b" * 40],
        )
        relay.check_group(3)

    def test_failed_removal_is_fatal(self):
        host = Mock()
        host.poll.return_value = None
        host.wait.side_effect = subprocess.TimeoutExpired("tart", 30)
        with patch("subprocess.run"), self.assertRaises(relay.FatalError):
            relay.discard("vm", host)


@patch.object(relay, "report")
@patch.object(relay, "publish")
@patch.object(relay, "pause_before_retry")
@patch.object(relay, "check_group")
@patch.object(relay, "cycle")
class Retries(unittest.TestCase):
    error = subprocess.CalledProcessError(1, ["gh", "api", "x", "long script"])

    def test_recovers(self, cycle, check, pause, publish, report):
        check.side_effect = [self.error, None, None]
        cycle.side_effect = [self.error, False]
        relay.supervise(3)
        self.assertEqual([c.args[0] for c in pause.call_args_list], [30, 60])
        self.assertEqual({c.args[0] for c in publish.call_args_list}, {0})

    def test_gives_up(self, cycle, check, pause, publish, report):
        cycle.side_effect = self.error
        with self.assertRaises(subprocess.CalledProcessError):
            relay.supervise(3)
        self.assertEqual(
            [c.args[0] for c in pause.call_args_list], list(relay.RETRY_DELAYS)
        )

    def test_healthy_service_resets_the_count(
        self, cycle, check, pause, publish, report
    ):
        results = iter([0, 0, relay.HEALTHY_SECONDS + 1, None])

        def run(group):
            served = next(results)
            if served is None:
                return False
            relay.online_since = time.monotonic() - served
            raise RuntimeError("Runner lost connection")

        cycle.side_effect = run
        relay.supervise(3)
        self.assertEqual([c.args[0] for c in pause.call_args_list], [30, 60, 30])

    def test_gives_up_when_every_job_fails(self, cycle, check, pause, publish, report):
        def run(group):
            relay.online_since = time.monotonic()
            raise RuntimeError("Guest runner exited with status 1")

        cycle.side_effect = run
        with self.assertRaises(RuntimeError):
            relay.supervise(3)
        self.assertEqual(pause.call_count, len(relay.RETRY_DELAYS))

    def test_completed_job_resets_the_count(self, cycle, check, pause, publish, report):
        cycle.side_effect = [self.error, True, self.error, False]
        relay.supervise(3)
        self.assertEqual([c.args[0] for c in pause.call_args_list], [30, 30])

    def test_sleep_is_not_a_failure(self, cycle, check, pause, publish, report):
        failures = len(relay.RETRY_DELAYS) + 2
        cycle.side_effect = [relay.Asleep()] * failures + [self.error, False]
        with patch.object(relay, "wait_until_awake") as wait:
            relay.supervise(3)
        self.assertEqual(wait.call_count, failures)
        self.assertEqual([c.args[0] for c in pause.call_args_list], [30])

    def test_failure_while_pausing_is_a_pause(
        self, cycle, check, pause, publish, report
    ):
        cycle.side_effect = self.error
        self.addCleanup(setattr, relay, "stopping", False)
        relay.stopping = True
        relay.supervise(3)
        pause.assert_not_called()

    def test_fatal_is_not_retried(self, cycle, check, pause, publish, report):
        check.side_effect = relay.FatalError("policy")
        with self.assertRaises(relay.FatalError):
            relay.supervise(3)
        pause.assert_not_called()
        cycle.assert_not_called()

    def test_pause_ends_the_wait(self, cycle, check, pause, publish, report):
        cycle.side_effect = self.error

        def stop(_):
            relay.stopping = True

        pause.side_effect = stop
        self.addCleanup(setattr, relay, "stopping", False)
        relay.supervise(3)
        cycle.assert_called_once_with(3)

    def test_offline_withdrawal(self, cycle, check, pause, publish, report):
        publish.side_effect = self.error
        cycle.return_value = False
        relay.supervise(3)
        cycle.assert_called_once_with(3)


class Leftovers(unittest.TestCase):
    name = "mac-relay-0123456789ab"

    def sweep(self, vms, busy=None, delete=None):
        """Run a sweep. busy is None when GitHub no longer lists the runner."""
        calls = []

        def command(*args, **_):
            if args[:2] == ("tart", "list"):
                return json.dumps(
                    [dict(Name=n, Running=running) for n, running in vms]
                ).encode()
            calls.append(args)
            if args[:2] == ("gh", "api") and (busy or delete):
                raise subprocess.CalledProcessError(1, args)
            if args[:2] == ("tart", "delete") and delete is False:
                raise subprocess.CalledProcessError(1, args)
            return b""

        def api(endpoint):
            if "?name=" in endpoint:
                found = [] if busy is None else [dict(id=5, name=self.name)]
                return dict(runners=found + [dict(id=6, name=self.name + "x")])
            self.assertTrue(endpoint.endswith("/runners/5"), endpoint)
            return dict(busy=busy)

        with (
            patch.object(relay, "command", side_effect=command),
            patch.object(relay, "api", side_effect=api),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            relay.sweep()
        return [(c[0], c[1]) if c[0] == "tart" else (c[0], c[-1]) for c in calls]

    def test_ignores_other_vms(self):
        names = ["mac-relay-base", "mac-relay-base-next", "mine", self.name + "-x"]
        self.assertEqual(self.sweep([(n, True) for n in names]), [])

    def test_unregisters_before_removing(self):
        calls = self.sweep([(self.name, True)], busy=False)
        endpoint = f"orgs/{relay.ORG}/actions/runners/5"
        self.assertEqual(calls, [("gh", endpoint), ("tart", "stop"), ("tart", "delete")])

    def test_removes_stopped_vm(self):
        self.assertEqual(self.sweep([(self.name, False)]), [("tart", "delete")])

    def test_leaves_a_busy_vm(self):
        self.assertEqual([c[0] for c in self.sweep([(self.name, True)], busy=True)], ["gh"])

    def test_unknown_state_is_not_removed(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.sweep([(self.name, True)], busy=False, delete=True)

    def test_failed_removal_is_fatal(self):
        with self.assertRaises(relay.FatalError):
            self.sweep([(self.name, False)], delete=False)


class Isolation(unittest.TestCase):
    def check(self, uid, mode):
        info = os.stat_result((mode, 0, 0, 1, uid, 0, 0, 0, 0, 0))
        with (
            patch("shutil.which", return_value="/x/softnet"),
            patch("os.stat", return_value=info),
        ):
            return relay.isolation()

    def test_needs_setuid_root(self):
        setuid = stat.S_IFREG | stat.S_ISUID | 0o755
        self.assertEqual(self.check(0, setuid), relay.SOFTNET)
        self.assertEqual(self.check(501, setuid), ())
        self.assertEqual(self.check(0, stat.S_IFREG | 0o755), ())
        with patch("shutil.which", return_value=None):
            self.assertEqual(relay.isolation(), ())


@unittest.skipUnless(sys.platform == "darwin", "Darwin notifications")
class Signal(unittest.TestCase):
    def test_other_processes_see_heavy_work(self):
        def read():
            args = ["notifyutil", "-g", relay.SIGNAL.decode()]
            return subprocess.run(args, capture_output=True, text=True).stdout.split()[-1]

        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(relay, "HOME", Path(folder)),
            patch.object(relay, "SIGNAL", b"org.open-cli-collective.mac-relay.test"),
            patch.object(relay, "signal_token", None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            seen = []
            for message in ["Starting", "Ready", "Building", "Reconnecting", "Paused"]:
                relay.report(message)
                seen.append(read())
        self.assertEqual(seen, ["1", "0", "1", "1", "0"])


class Lifetime(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, relay, "stopping", False)

    def test_stops_when_the_app_is_gone(self):
        with patch("os.getppid", side_effect=[7, 1]), patch("time.sleep"):
            relay.watch_parent(7)
        self.assertTrue(relay.stopping)

    @patch("time.sleep")
    def test_returns_after_a_steady_wake(self, sleep):
        self.addCleanup(setattr, relay, "sleeping", False)
        relay.sleep_soon()
        states = [True] * 5 + [False] + [True] * 15
        with patch.object(relay, "awake", side_effect=states) as awake:
            relay.wait_until_awake()
        self.assertEqual(awake.call_count, len(states))
        self.assertFalse(relay.sleeping)

    @patch.object(relay, "report")
    @patch("time.sleep")
    def test_waits_for_the_previous_supervisor(self, sleep, report):
        with patch("fcntl.flock", side_effect=[BlockingIOError, None]):
            self.assertTrue(relay.acquire(Mock()))
        sleep.side_effect = relay.stop
        with patch("fcntl.flock", side_effect=BlockingIOError):
            self.assertFalse(relay.acquire(Mock()))


class Log(unittest.TestCase):
    def test_every_line_has_local_time(self):
        script = """
import subprocess, sys, relay
with relay.timestamped():
    print("ours", flush=True)
    subprocess.run(["sh", "-c", "echo child; echo; echo error >&2; printf partial"])
    sys.exit(3)
"""
        result = subprocess.run(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=20,
            env={"TZ": "Etc/GMT+5"},
        )
        self.assertEqual(result.returncode, 3)
        lines = result.stdout.decode().splitlines()
        self.assertEqual(
            [line.split(" - ", 1)[1] for line in lines],
            ["ours", "child", "error", "partial"],
        )
        expected = time.time() - 5 * 3600
        for line in lines:
            value = line.split(" - ", 1)[0]
            self.assertRegex(value, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
            logged = time.strptime(value, "%Y-%m-%dT%H:%M:%S")
            self.assertLess(abs(calendar.timegm(logged) - expected), 30)


def step(number, name, start=None, end=None, conclusion=None):
    day = "2026-12-22T10:00:"
    return dict(
        number=number,
        name=name,
        conclusion=conclusion,
        started_at=start and day + start + "Z",
        completed_at=end and day + end + "Z",
    )


class Steps(unittest.TestCase):
    def setUp(self):
        self.job = relay.JobLog("mac-relay-1")
        self.job.run = (relay.ORG + "/Retune", "7", "2")
        self.output = io.StringIO()

    def update(self, status, *steps):
        job = dict(
            id=9,
            runner_name="mac-relay-1",
            head_branch="fix/x",
            head_sha="a" * 40,
            workflow_name="CI",
            name="rust / build",
            html_url="https://example.test/job/9",
            status=status,
            conclusion="failure",
            started_at="2026-12-22T10:00:01Z",
            completed_at="2026-12-22T10:01:09Z",
            steps=list(steps),
        )

        def api(endpoint):
            if endpoint.endswith("/actions/runs/7"):
                return dict(pull_requests=[dict(number=192)])
            if "/attempts/2/jobs" in endpoint:
                return dict(jobs=[dict(job, id=8, runner_name="other"), job])
            self.assertTrue(endpoint.endswith("/actions/jobs/9"), endpoint)
            return job

        with (
            patch.object(relay, "api", side_effect=api),
            contextlib.redirect_stdout(self.output),
        ):
            return self.job.update()

    def lines(self):
        prefix = (
            relay.ORG + "/Retune fix/x PR#192 aaaaaaa [CI: rust / build] "
            "https://example.test/job/9 "
        )
        return [
            line.split(" - ", 1)[-1].replace(prefix, "")
            for line in self.output.getvalue().splitlines()
        ]

    def test_logs_each_step_once(self):
        first = step(1, "Set up job", "01", "03", "success")
        self.assertFalse(
            self.update("in_progress", first, step(2, "Test", "03"), step(3, "Later"))
        )
        done = step(2, "Test", "03", "09", "failure")
        skipped = step(3, "Later", "09", "09", "skipped")
        self.assertTrue(self.update("completed", first, done, skipped))
        self.assertTrue(self.update("completed", first, done, skipped))
        self.assertEqual(
            self.lines(),
            [
                "Started building Set up job",
                "Finished building Set up job success 2000ms",
                "Started building Test",
                "Finished building Test failure 6000ms",
                "Finished job failure 68s",
            ],
        )

    def test_uses_local_step_time(self):
        self.update("in_progress", step(1, "Set up job", "01"))
        expected = datetime(2026, 12, 22, 10, 0, 1, tzinfo=timezone.utc).astimezone()
        self.assertTrue(
            self.output.getvalue().startswith(
                expected.strftime("%Y-%m-%dT%H:%M:%S") + " - Started building "
            )
        )

    @patch("threading.Thread")
    def test_rejects_unexpected_run(self, thread):
        for data in [b"", b"other/x 1 1\n", b"open-cli-collective/../x 1 1\n"]:
            job = relay.JobLog("vm")
            with patch.object(relay, "command", return_value=data):
                job.start()
            self.assertIsNone(job.run)
        thread.assert_not_called()

    def test_status_updates_without_repeating_the_log(self):
        with (
            tempfile.TemporaryDirectory() as folder,
            patch.object(relay, "HOME", Path(folder)),
            patch.object(relay, "last_report", None),
            contextlib.redirect_stdout(self.output),
        ):
            for message in ["Ready", "Ready", "Building · x", "Building · x", "Ready"]:
                relay.report(message)
                self.assertEqual((Path(folder) / "status").read_text(), message)
        self.assertEqual(self.output.getvalue(), "Ready\nReady\n")
