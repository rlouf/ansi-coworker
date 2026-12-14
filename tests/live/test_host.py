"""Operator diagnostics and cold-restore safeguards, with no external services."""

import os
import runpy
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from test_runtime import WORKSPACE

from ansi_coworker.bridge import state

DEPLOY = WORKSPACE.parent / "deploy"
CHECK = runpy.run_path(str(DEPLOY / "preflight.py"))
SNAPSHOT = runpy.run_path(str(DEPLOY / "snapshot.py"))


class HostChecks(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.profile = self.root / "profile"
        self.state = self.root / "state"
        self.target = self.root / "backup"
        self.state.mkdir(mode=0o700)
        self.profile.mkdir(mode=0o700)
        (self.profile / ".ansi").mkdir(mode=0o700)
        with closing(sqlite3.connect(self.profile / ".ansi/ansi.sqlite")) as db:
            db.execute("CREATE TABLE journal (seq INTEGER)")
        with closing(state.connect(self.state)) as db:
            db.execute(
                "INSERT INTO installation VALUES(1,'client','org','team','app','access','secret',NULL)"
            )

    def backup(self):
        return SNAPSHOT["backup"](self.state, self.profile, self.target)

    def test_requires_offline_pair_and_fresh_destination(self):
        for name in ("writer", "listener"):
            with (
                state.channel(self.state, name),
                self.assertRaisesRegex(ValueError, "stop both"),
            ):
                self.backup()
        self.backup()
        with self.assertRaises(FileExistsError):
            self.backup()
        with self.assertRaises(ValueError):
            SNAPSHOT["restore"](self.target, self.target / "nested")
        (self.target / "profile/.ansi/ansi.sqlite").write_bytes(b"damaged")
        with self.assertRaisesRegex(ValueError, "modified"):
            SNAPSHOT["restore"](self.target, self.root / "clone")
        self.assertFalse((self.root / "clone").exists())

    def test_incomplete_or_linked_state_fails_closed(self):
        (self.profile / ".ansi/models.toml").symlink_to(self.state / "bridge.sqlite")
        with self.assertRaisesRegex(ValueError, "link"):
            self.backup()
        with self.assertRaisesRegex(ValueError, "incomplete"):
            SNAPSHOT["inspect"](self.target)

    def test_private_storage_and_bound_app(self):
        self.state.chmod(0o755)
        with self.assertRaisesRegex(ValueError, "0700"):
            CHECK["storage"](self.state)
        values = {
            "LINEAR_CLIENT_ID": "client",
            "LINEAR_CLIENT_SECRET": "secret",
            "LINEAR_TEAM_ID": "team",
            "LINEAR_ACTOR_IDS": "human",
            "LINEAR_WEBHOOK_SECRET": "signing",
            "LINEAR_REDIRECT_URI": "https://example.test/oauth/callback",
        }
        with patch.dict(os.environ, values, clear=True):
            CHECK["receiver"](self.state)
            for key in (
                "LINEAR_TEAM_ID",
                "LINEAR_CLIENT_ID",
                "LINEAR_ORGANIZATION_ID",
                "LINEAR_APP_USER_ID",
            ):
                with (
                    patch.dict(os.environ, {key: "wrong"}),
                    self.assertRaisesRegex(ValueError, "mismatch"),
                ):
                    CHECK["receiver"](self.state)

    def test_share_contains_only_the_project_below_the_mount_root(self):
        project = self.root / "work/live"
        project.mkdir(parents=True)
        with patch.dict(os.environ, ANSI_SHELL_WORKSPACE_ROOT=str(project)):
            with self.assertRaisesRegex(ValueError, "dedicated parent"):
                CHECK["check_share"](project)
            os.environ["ANSI_SHELL_WORKSPACE_ROOT"] = str(project.parent)
            CHECK["check_share"](project)
            (project.parent / ".env").touch()
            with self.assertRaisesRegex(ValueError, "dedicated parent"):
                CHECK["check_share"](project)

    def test_specific_diagnostics_hide_raw_errors(self):
        samples = (
            (
                {"receiver": "running", "listener": {"status": "stopped"}},
                "liaison-listener disconnected",
            ),
            ([], "default model"),
            ([{"default": True, "auth": {"ready": False}}], "model credentials"),
        )
        for result, message in samples:
            with (
                patch.dict(
                    CHECK["running"].__globals__, command=Mock(return_value=result)
                ),
                self.assertRaisesRegex(ValueError, message),
            ):
                if isinstance(result, dict):
                    CHECK["running"](WORKSPACE)
                else:
                    CHECK["model"](False)
        with patch("subprocess.run") as run:
            run.return_value.returncode = 1
            run.return_value.stdout = b"secret"
            with self.assertRaisesRegex(ValueError, "^model probe failed$"):
                CHECK["command"]("ansi", error="model probe failed")
