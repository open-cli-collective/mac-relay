import calendar
import subprocess
import sys
import time
import unittest
from unittest.mock import Mock, patch

import relay


GROUP = dict(
    visibility="selected",
    restricted_to_workflows=True,
    selected_workflows=[path + "@" + "a" * 40 for path in relay.WORKFLOWS],
)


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
        relay.serve(42, listener)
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
        relay.serve(42, listener)
        self.assertEqual(listener.wait.call_count, 2)
        publish.assert_called_once_with(0)

    @patch.object(relay, "report")
    @patch.object(relay, "publish")
    @patch.object(relay, "boot")
    @patch.object(relay, "command", side_effect=subprocess.TimeoutExpired("guest", 1))
    @patch("subprocess.run")
    def test_disposes_failed_guest(self, run, command, boot, publish, report):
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
            [line.split(" ", 1)[1] for line in lines],
            ["ours", "child", "error", "partial"],
        )
        expected = time.time() - 5 * 3600
        for line in lines:
            value = line.split(" ", 1)[0]
            self.assertRegex(value, r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d$")
            logged = time.strptime(value, "%Y-%m-%dT%H:%M:%S")
            self.assertLess(abs(calendar.timegm(logged) - expected), 30)
