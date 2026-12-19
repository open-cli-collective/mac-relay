import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import time
import unittest


class Routing(unittest.TestCase):
    def test_event_boundary(self):
        workflow = Path(".github/workflows/build.yml").read_text()
        script = textwrap.dedent(workflow.split("run: |\n")[1].split("\n  build:")[0])
        repo = "open-cli-collective/Retune"
        for event, head, valid in [
            ("push", "", True),
            ("schedule", "", True),
            ("workflow_dispatch", "", True),
            ("pull_request", repo, True),
            ("pull_request", "fork/Retune", False),
            ("pull_request", "", False),
            ("pull_request_target", repo, False),
            ("workflow_run", "", False),
            ("release", "", True),
            ("merge_group", "", True),
        ]:
            for age, label in [
                (1, "macos-15"),
                (100, "macos-latest"),
                (1, "mac-relay-sequoia"),
            ]:
                with (
                    self.subTest(event=event, head=head, age=age, label=label),
                    tempfile.NamedTemporaryFile() as f,
                ):
                    env = dict(
                        os.environ,
                        EVENT=event,
                        HEAD_REPOSITORY=head,
                        REPOSITORY=repo,
                        ACTOR="owner",
                        HOSTED=label,
                        GITHUB_OUTPUT=f.name,
                        HEARTBEAT=str(int(time.time()) - age),
                    )
                    subprocess.run(["bash", "-e", "-c", script], env=env, check=True)
                    self.assertEqual(
                        b"local=true" in f.read(),
                        valid and age == 1 and label == "macos-15",
                    )
