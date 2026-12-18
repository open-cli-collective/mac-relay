import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import time
import unittest


class Selector(unittest.TestCase):
    def test_routes(self):
        source = Path(".github/workflows/select.yml").read_text()
        script = textwrap.dedent(source.split("run: |\n")[1])
        now = int(time.time())
        for trusted, value, local in [
            ("true", now, True), ("false", now, False), ("true", now-90, False),
            ("true", now+120, False), ("true", "", False), ("true", "bad", False),
            ("true", "1+2", False), ("true", "0000000000", False)
        ]:
            with self.subTest(value=value), tempfile.NamedTemporaryFile() as out:
                env = dict(os.environ, TRUSTED=trusted, HEARTBEAT=str(value), GITHUB_OUTPUT=out.name)
                subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=env, check=True)
                expected = "mac-relay-sequoia" if local else "macos-15"
                self.assertEqual(out.read().decode(), f"runner={expected}\n")
