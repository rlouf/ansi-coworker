"""Opt-in integration test of the real SDK, journal and session router."""

import json
import os
import select
import signal
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class RuntimeRoutingTest(unittest.TestCase):
    def test_issue_session_and_retry(self):
        with tempfile.TemporaryDirectory() as home:
            # Isolate all state and credentials. Refuse every shell command.
            env = {
                "HOME": home,
                "PATH": os.environ["PATH"],
                "ANSI_SHELL_CONTROLLER": "/bin/false",
            }

            def ansi(*args):
                result = subprocess.run(
                    ["ansi", *args, "--json"],
                    cwd=ROOT / "workspace",
                    env=env,
                    check=True,
                    stdout=subprocess.PIPE,
                    timeout=10,
                )
                return json.loads(result.stdout)

            with subprocess.Popen(
                ["ansi", "runtime", "serve"],
                cwd=ROOT / "workspace",
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
            ) as server:
                try:
                    # The pinned CLI flushes a readiness message after binding its socket.
                    ready, _, _ = select.select([server.stdout], [], [], 10)
                    self.assertTrue(ready, "timeout during runtime startup")
                    self.assertIn(b"Runtime is running", server.stdout.readline())
                    status = ansi("runtime", "status")
                    self.assertEqual(status["pid"], server.pid)

                    def publish(step, run="example"):
                        output = subprocess.check_output(
                            [
                                "ansi-coworker",
                                "event",
                                step,
                                "--run",
                                run,
                                "--socket",
                                status["socket"],
                            ],
                            cwd=ROOT,
                            env=env,
                            timeout=10,
                        )
                        return json.loads(output)

                    first = publish("question")
                    retry = publish("question")
                    self.assertTrue(first["inserted"])
                    self.assertFalse(retry["inserted"])
                    self.assertEqual(first["event_id"], retry["event_id"])
                    for receipt in (first, publish("delegate"), publish("reply")):
                        self.assertEqual(receipt["route_count"], 1)
                    publish("question", run="different-issue")
                    sessions = ansi("ls")
                    self.assertEqual(sorted(s["turns"] for s in sessions), [1, 3])
                    self.assertEqual({s["agent"] for s in sessions}, {"liaison"})
                finally:
                    server.send_signal(signal.SIGINT)
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        raise


if __name__ == "__main__":
    unittest.main()
