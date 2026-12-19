import subprocess
import unittest
from unittest.mock import Mock, patch

import relay


GROUP = dict(
    visibility="selected",
    restricted_to_workflows=True,
    selected_workflows=list(relay.WORKFLOWS),
)


class Controller(unittest.TestCase):
    def test_scope(self):
        for changes in [
            {},
            {"visibility": "all"},
            {"restricted_to_workflows": False},
            {"selected_workflows": ["other"]},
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
                    with self.assertRaises(RuntimeError):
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
