"""Exercise the Darwin setup and process lifecycle on both CI platforms."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_setup import ROOT

from ansi_coworker import bootstrap, host, managed, prerequisites, wizard
from ansi_coworker.install import Installation


class MacSetup(unittest.TestCase):
    def setUp(self):
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(
            patch.dict(
                os.environ,
                {"HOME": str(self.home), "PATH": os.environ["PATH"]},
                clear=True,
            )
        )
        self.target = Installation(ROOT)

    def test_native_downloads_and_intel_message(self):
        with patch.object(sys, "platform", "darwin"), patch("os.uname") as uname:
            uname.return_value.machine = "arm64"
            for name in ("ansi", "uv", "cloudflared"):
                url, digest, files = bootstrap.tools()[name]
                self.assertIn("darwin", url)
                self.assertTrue(files)
                self.assertNotEqual(digest, bootstrap.LINUX[name][1])
            uname.return_value.machine = "x86_64"
            with self.assertRaisesRegex(ValueError, "Intel Macs"):
                bootstrap.tools()

    def test_vfkit_preflight_and_runtime_use_the_same_executable(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch("os.uname", return_value=SimpleNamespace(machine="arm64")),
            patch("platform.mac_ver", return_value=("15.0", "", "")),
            patch.object(host, "command", return_value=b"1") as sysctl,
            patch.dict(os.environ, ANSI_VFKIT=sys.executable),
            patch.object(prerequisites, "prepare_linux", side_effect=AssertionError),
            patch.object(self.target, "binaries") as binaries,
        ):
            prerequisites.prepare_tools(self.target)
            binaries.assert_called_once()
            host.virtualization()
            self.assertEqual(
                self.target.runtime_env()["ANSI_VFKIT"],
                os.path.realpath(sys.executable),
            )
            sysctl.return_value = b"0"
            with self.assertRaisesRegex(ValueError, "virtualization"):
                host.virtualization()
            os.environ["ANSI_VFKIT"] = "/missing/vfkit"
            with self.assertRaisesRegex(ValueError, "ANSI_VFKIT"):
                host.virtualization()

    def test_installing_vfkit_is_optional(self):
        with (
            patch.object(sys, "platform", "darwin"),
            patch.object(host, "vfkit", return_value=None),
            patch("shutil.which", return_value="/opt/homebrew/bin/brew"),
            patch.object(wizard, "confirm", side_effect=[False, True]),
            patch.object(self.target, "binaries"),
            patch("subprocess.run", return_value=SimpleNamespace(returncode=0)) as run,
        ):
            prerequisites.prepare_tools(self.target)
            run.assert_not_called()
            prerequisites.prepare_tools(self.target)
            run.assert_called_once_with(
                ["/opt/homebrew/bin/brew", "install", "vfkit"], check=False
            )

    def test_cross_invocation_stop_uses_only_the_launch_socket(self):
        with (
            patch.object(managed, "sys", SimpleNamespace(platform="darwin")),
            wizard.locked(self.target),
        ):
            owner = managed.Services(self.target)
            later = managed.Services(self.target)
            try:
                program = """
import signal, time
from pathlib import Path
signal.signal(signal.SIGINT, lambda *_: exit(0))
try:
    Path("ready").touch()
    time.sleep(60)
finally:
    Path("finished").touch()
"""
                owner.launch("runtime", [sys.executable, "-c", program], {}, self.home)
                host.until((self.home / "ready").exists, 5, "Service did not start")
                self.assertTrue(later.running("runtime"))
                record = owner.record("runtime")
                original = record.read_text()
                try:
                    wizard.save(
                        record, json.dumps({"pid": os.getpid(), "instance": "f" * 32})
                    )
                    later.stop("runtime")
                finally:
                    wizard.save(record, original)
                self.assertTrue(later.running("runtime"))
                self.assertFalse((self.home / "finished").exists())
                later.stop("runtime")
                self.assertFalse(owner.running("runtime"))
                self.assertTrue((self.home / "finished").exists())
                self.assertFalse(list(self.target.state.glob(".ctl-*")))
            finally:
                owner.rollback()

    def test_child_exit_releases_the_socket(self):
        with (
            patch.object(managed, "sys", SimpleNamespace(platform="darwin")),
            wizard.locked(self.target),
        ):
            owner = managed.Services(self.target)
            owner.launch("tunnel", [sys.executable, "-c", "pass"], {}, self.home)
            self.assertEqual(owner.children["tunnel"].process.wait(timeout=5), 0)
            self.assertFalse(owner.running("tunnel"))
            owner.rollback()
            self.assertFalse(list(self.target.state.glob(".ctl-*")))
