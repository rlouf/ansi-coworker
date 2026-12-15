"""Guided GitHub, with disposable profiles and local API endpoints."""

import io
import os
import secrets
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from test_setup import ANSWERS, ROOT, SECRET, SIGNING, TEAM

from ansi_coworker import (
    github_app,
    github_connection,
    github_host,
    managed,
    operations,
    routing,
    settings,
    wizard,
)
from ansi_coworker import github_setup as setup
from ansi_coworker.__main__ import main
from ansi_coworker.bridge import github, linear, server, state
from ansi_coworker.install import Installation

REPO = "example/private"
TOKEN = "github_pat_" + secrets.token_hex()
HOOK = secrets.token_hex()


class GitHubSetup(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ, {"HOME": home, "PATH": os.environ["PATH"]}, clear=True
            )
        )
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.target = Installation(ROOT)
        target = self.target
        target.data.mkdir(parents=True, mode=0o700)
        target.workspace.mkdir(parents=True, mode=0o700)
        self.settings = {
            settings.key(k): settings.validate(k, v)
            for k, v in zip(wizard.FIELDS, ANSWERS)
        }
        with settings.locked(target), closing(state.connect(target.state)) as db:
            settings.save(target.receiver, settings.render("", self.settings))
            db.execute(
                "INSERT INTO installation VALUES(1,'client','org',?,'app','access','refresh',0)",
                (TEAM,),
            )
        self.services = managed.Services(target)
        self.connection = github_connection.Connection(REPO, TOKEN, HOOK)

    def activate(self, connection):
        with (
            patch.object(managed, "Services", return_value=self.services),
            patch.object(github_connection, "prepare"),
        ):
            current = operations.inspect(self.target)
            change = operations.plan(current, operations.GitHub(connection))
            operations.apply(change, approved=True, services=self.services)

    def tearDown(self):
        for secret in (TOKEN, SECRET, SIGNING, HOOK):
            self.assertNotIn(secret, self.output.getvalue())
        self.assertNotIn(github_connection.TOKEN, os.environ)

    def test_build_uses_pinned_source_and_proxy_without_receiver_credentials(self):
        root = self.target.data / "host"
        (root / "bin").mkdir(parents=True)
        proxy = "https://proxy.example.org"
        with (
            patch.dict(
                os.environ,
                HTTPS_PROXY=proxy,
                GITHUB_PERSONAL_ACCESS_TOKEN=TOKEN,
                LINEAR_CLIENT_SECRET=SECRET,
            ),
            patch("shutil.which", return_value="/bin/tool"),
            patch("subprocess.run") as git,
            patch("subprocess.Popen") as cargo,
            patch("shutil.copy"),
        ):
            git.return_value.returncode = 0
            git.return_value.stdout = github_host.REVISION.encode()
            cargo.return_value.__enter__.return_value.wait.return_value = 0
            github_host.build(root)
        self.assertIn(github_host.REVISION, git.call_args_list[1].args[0])
        self.assertIn("--locked", cargo.call_args.args[0])
        for call in (*git.call_args_list, cargo.call_args):
            env = call.kwargs["env"]
            self.assertEqual(env["HTTPS_PROXY"], proxy)
            self.assertNotIn(TOKEN, env.values())
            self.assertNotIn(SECRET, env.values())

    def test_app_wizard_selects_an_installation_and_keeps_signing_separate(self):
        key = self.target.home / "coworker.pem"
        subprocess.run(
            ["openssl", "genrsa", "-out", str(key), "2048"],
            check=True,
            capture_output=True,
        )
        key.chmod(0o600)
        account = {"type": "User", "id": 13, "login": "operator"}
        info = {
            "id": 317,
            "app_id": 41,
            "account": account,
            "permissions": {
                "contents": "write",
                "issues": "read",
                "pull_requests": "write",
            },
        }
        with (
            patch(
                "click.termui.visible_prompt_func",
                side_effect=["?", "3", "41", "317", str(key), "y", "y"],
            ),
            patch.object(wizard, "hidden", return_value=HOOK),
            patch.object(
                github_app,
                "api",
                side_effect=[
                    info,
                    {"token": TOKEN},
                    {
                        "total_count": 2,
                        "repositories": [{"full_name": "operator/tool"}],
                    },
                ],
            ) as api,
            patch.object(github_host, "prepare") as prepare,
            patch.object(github_host, "runtime", return_value={}),
            patch("ansi_coworker.host.command", return_value={"ok": True}),
        ):
            setup.setup(self.target)
        prepare.assert_called_once_with(self.target, coding=True)
        self.assertEqual(api.call_args_list[0].args[1], "/app/installations/317")
        self.assertEqual(api.call_args.args[1], "/installation/repositories?per_page=1")
        self.assertIn("2 accessible repositories", self.output.getvalue())
        self.assertIn("Choose the App for coding", self.output.getvalue())
        self.assertIn("/settings/installations/12345", self.output.getvalue())
        self.assertIn("follow-up commit", self.output.getvalue())
        connection = github_connection.load(self.target)
        self.assertEqual(connection.repo, "operator/*")
        self.assertEqual(connection.reviewer, "13")
        self.assertNotIn(github_app.KEY, connection.receiver())
        self.assertNotIn(github_connection.TOKEN, connection.values())
        self.assertEqual(connection.receiver()[github_connection.SIGNING], HOOK)
        self.assertNotIn(key.read_text(), self.target.github.read_text())
        self.assertNotIn(api.call_args.args[0], self.output.getvalue())
        with patch.object(github_app, "api", return_value={"token": TOKEN}) as api:
            self.assertEqual(connection.app.token("operator/tool"), TOKEN)
            self.assertEqual(
                api.call_args.args[2],
                {"repositories": ["tool"], "permissions": {"contents": "read"}},
            )
            connection.app.token("operator/tool", review=True)
            self.assertEqual(
                api.call_args.args[2]["permissions"],
                {"contents": "read", "pull_requests": "read"},
            )
            connection.app.token("operator/tool", write=True)
            self.assertEqual(
                api.call_args.args[2]["permissions"],
                {"contents": "write", "pull_requests": "write"},
            )
        key.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "0600"):
            connection.runtime(self.target)

    def test_reusing_an_app_skips_new_credentials_and_keeps_webhook_guidance(self):
        app = github_app.App("41", "317", str(self.target.home / "coworker.pem"))
        existing = github_connection.Connection("operator/*", "", HOOK, app, "13")
        account = {"type": "User", "id": 13, "login": "operator"}
        with (
            patch.object(github_app.App, "validate"),
            patch.object(github_app.App, "verify", return_value=(account, 2)),
            patch("click.termui.visible_prompt_func", side_effect=["y", "y", "y"]),
            patch.object(wizard, "hidden") as hidden,
        ):
            updated = setup.connect_app(
                self.target, existing, linear.Config.load(self.settings)
            )
        self.assertEqual(updated, existing)
        hidden.assert_not_called()
        self.assertNotIn("generate a private key", self.output.getvalue())
        self.assertIn("/webhooks/github", self.output.getvalue())

    def test_existing_installation_can_connect_rotate_and_disconnect(self):
        receiver = self.target.receiver.read_bytes()
        with (
            patch.object(sys, "argv", ["ansi-coworker", "setup", "--github"]),
            patch.object(sys.stdin, "isatty", return_value=True),
            patch.object(Installation, "binaries"),
            patch.object(
                github_connection, "verify_account", return_value=("operator", REPO)
            ) as verify,
            patch.object(github_host, "prepare"),
            patch.object(github_host, "runtime", return_value={}),
            patch("ansi_coworker.host.command", return_value={"ok": True}),
            patch(
                "click.termui.visible_prompt_func",
                side_effect=[
                    "2",
                    REPO,
                    "y",
                    "y",
                    "1",
                    "2",
                    "",
                    "y",
                    "n",
                    "y",
                    "2",
                    "y",
                ],
            ),
            patch.object(wizard, "hidden", side_effect=[TOKEN, HOOK]),
        ):
            main()
            self.assertEqual(self.target.github.stat().st_mode & 0o777, 0o600)
            self.assertEqual(github_connection.load(self.target), self.connection)
            verify.assert_awaited_once_with(REPO, TOKEN)
            self.assertIn("watch PR #42", self.output.getvalue())
            self.assertIn("/webhooks/github", self.output.getvalue())
            main()
            self.assertEqual(github_connection.load(self.target).signing, "")
            main()
            self.assertFalse(self.target.github.exists())
        self.assertEqual(self.target.receiver.read_bytes(), receiver)

    def test_invalid_repo_cancel_and_bad_token_keep_linear_unchanged(self):
        with (
            patch("click.termui.visible_prompt_func", side_effect=["2", "../private"]),
            self.assertRaisesRegex(ValueError, "owner/repository"),
        ):
            setup.setup(self.target)
        with (
            patch("click.termui.visible_prompt_func", side_effect=["2", REPO]),
            patch.object(wizard, "hidden", return_value="invalid"),
            self.assertRaisesRegex(ValueError, "fine-grained"),
        ):
            setup.setup(self.target)
        with (
            patch(
                "click.termui.visible_prompt_func", side_effect=["2", REPO, "n", "n"]
            ),
            patch.object(wizard, "hidden", return_value=TOKEN),
            patch.object(
                github_connection, "verify_account", return_value=("operator", REPO)
            ),
            patch.object(github_host, "prepare") as prepare,
        ):
            setup.setup(self.target)
            prepare.assert_not_called()
        self.assertFalse(self.target.github.exists())
        self.assertTrue(self.target.receiver.exists())

    def test_read_only_config_does_not_send_token_to_receiver(self):
        for connection in (self.connection, github_connection.Connection(REPO, TOKEN)):
            with self.subTest(feedback=bool(connection.signing)):
                self.activate(connection)
                with (
                    patch.object(self.services, "launch") as launch,
                    patch("ansi_coworker.managed.until"),
                ):
                    self.services.receiver()
                env = launch.call_args.args[2]
                if connection.signing:
                    self.assertEqual(env[github_connection.SIGNING], HOOK)
                    self.assertEqual(env["ANSI_LINEAR_GITHUB_WEBHOOK"], "1")
                else:
                    self.assertNotIn(github_connection.TOKEN, env)
                    self.assertNotIn(github_connection.SIGNING, env)
        self.target.github.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "0600"):
            github_connection.load(self.target)

    def test_coding_workspace_upgrades_once_without_replacing_custom_files(self):
        target = self.target
        root = github_host.home(target, coding=True)
        old = root / "work-v2/live"
        old.mkdir(parents=True)
        (old / "custom").write_text("mine")
        live = github_host.coding_workspace(target, root)
        self.assertNotEqual(live.parent, old.parent)
        self.assertFalse((live / "agents/packer.md").exists())
        self.assertEqual((old / "custom").read_text(), "mine")
        for name in (
            "skills/answer/bin/github-work",
            "skills/answer/SKILL.md",
            "events/github.feedback.json",
            "agents/liaison.md",
        ):
            self.assertEqual(
                (live / name).read_bytes(), (ROOT / "live" / name).read_bytes()
            )
        with patch.object(target, "prepare_workspace") as prepare:
            self.assertEqual(github_host.coding_workspace(target, root), live)
            prepare.assert_not_called()

    def test_runtime_keeps_secrets_out_of_workspace_and_checks_manifest(self):
        target = self.target
        root = github_host.home(target)
        for name in (github_host.PLUGIN, github_host.LISTENER):
            plugin = root / ".ansi/plugins" / name
            plugin.mkdir(parents=True)
            (plugin / "plugin.yaml").write_bytes(
                (ROOT / "plugins" / name / "plugin.yaml").read_bytes()
            )
        (root / "bin").mkdir()
        for name in ("ansi", "ansi-runtime", github_host.SERVER, "ansi-shell-guest"):
            tool = root / "bin" / name
            tool.touch(mode=0o700)
        with patch.dict(os.environ, PATH=str(root / "bin")):
            env = self.connection.runtime(target)
            self.assertNotIn(github_connection.TOKEN, target.runtime_env())
            self.assertNotIn(HOOK, env.values())
            self.assertNotIn(SECRET, env.values())
            self.assertEqual(env[github_connection.TOKEN], TOKEN)
            self.assertEqual(env[github_connection.REPO], REPO)
            self.assertEqual(env["CODEX_HOME"], str(target.home / ".codex"))
            self.assertFalse(Path(env["HOME"]).is_relative_to(target.workspace.parent))
            (target.workspace / "plugins/github-reads").mkdir(parents=True)
            with self.assertRaisesRegex(ValueError, "manifest"):
                self.connection.runtime(target)

    def test_restart_failure_restores_previous_settings_and_keeps_tunnel(self):
        old = github_connection.Connection(REPO, TOKEN)
        self.activate(old)
        with (
            patch.object(self.services, "running", return_value=True),
            patch.object(self.services, "stop") as stop,
            patch.object(self.services, "receiver") as receiver,
            patch.object(
                self.services, "runtime", side_effect=[ValueError("failed"), None]
            ) as runtime,
            self.assertRaisesRegex(ValueError, "failed"),
        ):
            self.activate(self.connection)
        self.assertEqual(
            [c.args[0] for c in stop.call_args_list], ["receiver", "runtime"]
        )
        self.assertEqual((receiver.call_count, runtime.call_count), (2, 2))
        self.assertEqual(github_connection.load(self.target), old)


class GitHubAPI(unittest.IsolatedAsyncioTestCase):
    async def test_only_checks_selected_repo_and_authenticated_user(self):
        requests = []

        async def handler(request):
            self.assertEqual(request.headers["Authorization"], "Bearer " + TOKEN)
            requests.append(request.path)
            if request.path == "/user":
                return web.json_response(
                    {"type": "User", "login": "operator", "id": 13}
                )
            if request.path == f"/repos/{REPO}":
                return web.json_response({"full_name": REPO})
            if request.path == "/repos/denied/other":
                raise web.HTTPNotFound()
            return web.json_response([])

        app = web.Application()
        app.router.add_get("/{path:.*}", handler)
        async with TestServer(app) as local:
            with patch.object(
                github_connection, "API", str(local.make_url("/")).rstrip("/")
            ):
                self.assertEqual(
                    await github_connection.verify_account(REPO, TOKEN),
                    ("operator", REPO),
                )
                self.assertEqual(
                    requests,
                    [
                        "/user",
                        f"/repos/{REPO}",
                        *(
                            f"/repos/{REPO}/{path}"
                            for path in ("commits", "issues", "pulls")
                        ),
                    ],
                )
                with self.assertRaisesRegex(ValueError, "permissions"):
                    await github_connection.verify_account("denied/other", TOKEN)

    async def test_signed_probe_checks_the_real_receiver_without_waking_ansi(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            closing(state.connect(Path(tmp))) as db,
        ):
            gh = github.GitHub(REPO, HOOK, owner=13)
            config = linear.Config(
                "client",
                SECRET,
                SIGNING,
                "https://example.test/oauth/callback",
                TEAM,
                frozenset(["actor"]),
                github=gh,
            )
            with patch.object(github.GitHub, "connected", return_value=gh):
                for linear_only in (True, False):
                    app = server.application(
                        Path(tmp), db, config, linear_only=linear_only
                    )
                    async with TestServer(app) as local:
                        url = str(local.make_url("/oauth/callback"))
                        self.assertEqual(
                            await routing.github_ping(url, HOOK), not linear_only
                        )
                        self.assertFalse(await routing.github_ping(url, "wrong"))
            self.assertIsNone(db.execute("SELECT 1 FROM inbox").fetchone())
            self.assertIsNone(db.execute("SELECT 1 FROM deliveries").fetchone())
