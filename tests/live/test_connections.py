"""Real loopback callbacks, disposable profiles and simulated provider replies."""

import asyncio
import html
import io
import json
import re
import tempfile
import time
import unittest
from contextlib import closing, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import parse_qs, urljoin, urlsplit

import test_setup
from aiohttp import ClientSession, UnixConnector
from aiohttp.test_utils import TestServer
from fixture import event
from test_setup import ORIGIN, OTHER, OWNER, SECRET, SIGNING, TEAM

from ansi_coworker import (
    control,
    directory,
    funnel,
    github_connection,
    github_setup,
    managed,
    manifest,
    operations,
    routing,
    settings,
    ui,
    verification,
    wizard,
)
from ansi_coworker.bridge import linear, state, webhooks
from ansi_coworker.github_app import App, GitHubError

REDIRECT = ORIGIN + settings.CALLBACK
CREATED = datetime(2026, 1, 1, 10, tzinfo=UTC)
HOOK = ORIGIN + "/webhooks/github"
SIGN = "fixture webhook secret value"
APP_RESPONSE = {
    "id": 35,
    "slug": "test-agent",
    "pem": "-----BEGIN PRIVATE KEY-----\nfixture",
    "webhook_secret": SIGN,
}
INSTALL_URL = "https://github.com/apps/test-agent/installations/new"
END = {"hasNextPage": False, "endCursor": None}
USER = {
    "id": OWNER,
    "active": True,
    "app": False,
    "name": "Operator",
    "displayName": "tester",
}


class Browser(unittest.IsolatedAsyncioTestCase):
    async def test_linear_callback_only_accepts_current_state_once(self):
        result = asyncio.get_running_loop().create_future()
        async with (
            TestServer(directory.callback_app("good", result)) as server,
            ClientSession() as client,
        ):
            url = str(server.make_url(settings.CALLBACK))
            for query in (
                "?code=a",
                "?state=bad&code=x",
                "?state=good&state=bad&code=x",
            ):
                response = await client.get(url + query)
                self.assertEqual(response.status, 400)
                self.assertFalse(result.done())
            self.assertEqual(
                (await client.post(server.make_url("/webhooks/linear"))).status, 404
            )
            self.assertEqual((await client.get(url + "?state=good&code=x")).status, 200)
            self.assertEqual(await result, "x")
            self.assertEqual((await client.get(url + "?state=good&code=x")).status, 400)

    async def test_private_link_pkce_and_socket_are_temporary(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "callback.sock"
            config = directory.Credentials("client", SECRET, REDIRECT)
            api = linear.Linear(None, config, None)
            link = asyncio.get_running_loop().create_future()
            with (
                patch.object(routing, "socket_path", return_value=path),
                patch.object(ui, "private_link", side_effect=link.set_result),
                patch.object(
                    api, "tokens", return_value=("access", "refresh", 42)
                ) as exchange,
                redirect_stdout(io.StringIO()) as out,
            ):
                task = asyncio.create_task(
                    directory.authorize(None, api, wizard.linear_link)
                )
                url = await asyncio.wait_for(link, 2)
                query = parse_qs(urlsplit(url).query)
                self.assertEqual(query["actor"], ["app"])
                self.assertIn("Invalid redirect URI", out.getvalue())
                async with (
                    ClientSession(connector=UnixConnector(path=str(path))) as http,
                    http.get(
                        "http://localhost/oauth/callback",
                        params={"state": query["state"][0], "code": "test"},
                    ) as response,
                ):
                    self.assertEqual(response.status, 200)
                self.assertEqual(
                    await asyncio.wait_for(task, 2), ("access", "refresh", 42)
                )
                self.assertTrue(exchange.call_args.kwargs["code_verifier"])
                self.assertNotIn(query["state"][0], out.getvalue())
                self.assertFalse(path.exists())

    async def test_directory_follows_pages_and_omits_inactive_people_and_apps(self):
        def page(nodes, page_info=END):
            return {
                "team": {"id": TEAM, "members": {"nodes": nodes, "pageInfo": page_info}}
            }

        first = page(
            [dict(USER, active=False), dict(USER, app=True)],
            {"hasNextPage": True, "endCursor": "second"},
        )
        api = AsyncMock()
        api.graphql.side_effect = [first, page([USER])]
        self.assertEqual(
            await directory.directory(api, "access", TEAM), {OWNER: "Operator (tester)"}
        )
        self.assertEqual(api.graphql.call_args.kwargs["after"], "second")
        api.graphql.side_effect = [first, first]
        with self.assertRaises(linear.Failure):
            await directory.directory(api, "access", TEAM)
        api.graphql.side_effect = [{"team": {"id": OTHER}}]
        with self.assertRaises(linear.Failure):
            await directory.directory(api, "access", TEAM)

    async def test_github_saves_registration_before_redirecting_to_install(self):
        link = asyncio.get_running_loop().create_future()
        target = SimpleNamespace(
            state=Path(self.enterContext(tempfile.TemporaryDirectory()))
        )
        config = SimpleNamespace(secret=SECRET, signing=SIGNING)
        with (
            patch.object(ui, "private_link", side_effect=link.set_result),
            patch.object(manifest, "api", return_value=APP_RESPONSE) as post,
            redirect_stdout(io.StringIO()) as output,
        ):
            task = asyncio.create_task(
                manifest.register(
                    target, config, "example", HOOK, github_setup.registration_link
                )
            )
            url = await asyncio.wait_for(link, 2)
            port = urlsplit(url).port
            self.assertIn(f"-L 127.0.0.1:{port}:127.0.0.1:{port}", output.getvalue())
            self.assertNotIn(urlsplit(url).path, output.getvalue())
            async with ClientSession() as client:
                async with client.get(
                    url, headers={"Host": "remote.example"}
                ) as response:
                    self.assertEqual(response.status, 404)
                async with client.get(url) as response:
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    page = await response.text()
                action = re.search('action="([^"]+)"', page)[1]
                self.assertTrue(
                    action.startswith(
                        "https://github.com/organizations/example/settings/apps/new?"
                    )
                )
                nonce = parse_qs(urlsplit(action).query)["state"][0]
                form = json.loads(html.unescape(re.search('value="([^"]+)"', page)[1]))
                self.assertFalse(form["public"])
                self.assertEqual(form["hook_attributes"]["url"], HOOK)
                self.assertEqual(form["default_permissions"], manifest.PERMISSIONS)
                self.assertEqual(form["default_events"], manifest.EVENTS)
                self.assertNotIn("secret", page)
                callback = form["redirect_url"]
                for params in (
                    {"state": "bad", "code": "a"},
                    {"state": nonce, "code": "../../"},
                    {"state": nonce, "code": ["a", "b"]},
                ):
                    async with client.get(
                        callback, params=params, allow_redirects=False
                    ) as response:
                        self.assertEqual(response.status, 400)
                    self.assertFalse(task.done())
                    post.assert_not_called()
                async with client.get(
                    callback,
                    params={"state": nonce, "code": "xyz"},
                    allow_redirects=False,
                ) as response:
                    self.assertEqual(response.status, 303)
                    self.assertEqual(response.headers["Location"], INSTALL_URL)
                    self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
                    self.assertEqual(response.headers["Cache-Control"], "no-store")
                    self.assertEqual(await response.read(), b"")
                    saved = manifest.resume(target, config)
                    self.assertEqual(saved.key(target).read_text(), APP_RESPONSE["pem"])
            self.assertEqual(await asyncio.wait_for(task, 2), saved)
            post.assert_called_once_with(None, "/app-manifests/xyz/conversions", {})
            self.assertNotIn(nonce, output.getvalue())
            self.assertNotIn(SIGN, output.getvalue())

    async def test_failed_registration_keeps_provider_errors_out_of_the_browser(self):
        link = asyncio.get_running_loop().create_future()
        with (
            patch.object(
                manifest.secrets, "token_urlsafe", side_effect=["ticket", "nonce"]
            ),
            patch.object(manifest, "api", side_effect=GitHubError("private error")),
        ):
            task = asyncio.create_task(
                manifest.register(
                    None, None, "", "", lambda url, port: link.set_result(url)
                )
            )
            callback = urljoin(await asyncio.wait_for(link, 2), "/callback")
            async with (
                ClientSession() as client,
                client.get(
                    callback,
                    params={"state": "nonce", "code": "xyz"},
                    allow_redirects=False,
                ) as response,
            ):
                self.assertEqual(response.status, 502)
                self.assertNotIn("Location", response.headers)
                body = await response.text()
                self.assertIn("terminal", body)
                self.assertNotIn("private error", body)
                self.assertNotIn("xyz", body)
            with self.assertRaisesRegex(GitHubError, "private error"):
                await asyncio.wait_for(task, 2)


class Connections(unittest.TestCase):
    def setUp(self):
        fixture = self.fixture = test_setup.Setup()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        self.target = fixture.target
        self.output = self.enterContext(redirect_stdout(io.StringIO()))

    def tearDown(self):
        for value in (SECRET, SIGNING, SIGN):
            self.assertNotIn(value, self.output.getvalue())

    def first(self, approve):
        target = self.target
        grant = ("access", "refresh", time.time() + 300)
        api = linear.Linear

        async def graphql(access, query, **kw):
            if query == directory.TEAMS:
                return {
                    "teams": {
                        "nodes": [{"id": TEAM, "name": "Example", "key": "EX"}],
                        "pageInfo": END,
                    }
                }
            if query == linear.IDENTITY:
                return {
                    "viewer": {"id": "app", "organization": {"id": "org"}},
                    "team": {"id": TEAM},
                }
            self.assertEqual(query, directory.MEMBERS)
            return {"team": {"id": TEAM, "members": {"nodes": [USER], "pageInfo": END}}}

        with (
            settings.locked(target),
            patch.object(directory, "authorize", return_value=grant),
            patch.object(api, "graphql", side_effect=graphql),
            patch.object(ui, "hidden", side_effect=[SECRET, SIGNING]),
            patch(
                "click.termui.visible_prompt_func",
                side_effect=[
                    "1",
                    "client",
                    "",
                    "1",
                    *(["y"] if approve else ["n", "2"]),
                ],
            ),
        ):
            return wizard.configure(target, select_endpoint=lambda _: REDIRECT)

    def test_confirm_before_activating_named_accounts(self):
        self.assertIsNone(self.first(False))
        self.assertFalse(self.target.receiver.exists())
        self.assertFalse((self.target.state / "bridge.sqlite").exists())
        self.assertEqual(self.first(True).actors, {OWNER})
        self.assertIn("Operator (tester)", self.output.getvalue())
        with managed.database(self.target) as db:
            self.assertTrue(managed.authorized(db))
        self.assertNotIn("refresh", self.target.receiver.read_text())
        self.assertFalse(self.target.draft.exists())

    def test_dashboard_and_check_do_not_reauthorize_or_contact_providers(self):
        self.first(True)
        with (
            patch.object(linear.Linear, "graphql", side_effect=AssertionError),
            patch.object(directory, "authorize", side_effect=AssertionError),
            patch.object(routing, "probe", side_effect=AssertionError),
        ):
            for args in ((), ("setup",), ("configure",)):
                output = self.fixture.cli(*args, answers=[""], tty=True)
                self.assertIn("Operator (tester)", output)
                self.assertIn("Start the agent", output)
                self.assertIn("Change who can use ansi", output)
            self.fixture.cli("setup", "--check")

    def test_dashboard_distinguishes_a_valid_grant_from_a_rejected_session(self):
        self.first(True)
        with closing(state.connect(self.target.state)) as db:
            db.execute(
                "INSERT INTO rejected_session VALUES(1,?,403,'Check team access.')",
                (time.time(),),
            )
        output = self.fixture.cli("setup", answers=[""])
        self.assertIn("HTTP 403", output)
        self.assertIn("Check team access.", output)
        current = operations.inspect(self.target)
        with patch.object(directory, "installed", return_value=None):
            (check,) = operations.verify(current, only=[operations.Probe.LINEAR])
        self.assertTrue(check.ok)
        self.assertIn("Test a conversation in Linear", check.detail)

    def session_check(self, *, status=1, **overrides):
        session = {
            "id": "private-thread",
            "appUser": {"id": "app"},
            "issue": {"team": {"id": TEAM}},
            "creator": {"id": OWNER},
            "createdAt": CREATED.isoformat(),
            **overrides,
        }
        nodes = [
            dict(session, id="other-app", appUser={"id": "different"}),
            dict(session, id="other-team", issue={"team": {"id": OTHER}}),
            session,
        ]
        identity = {
            "viewer": {"id": "app", "organization": {"id": "org"}},
            "team": {"id": TEAM},
        }
        with (
            patch.object(
                linear.Linear,
                "graphql",
                side_effect=[identity, {"agentSessions": {"nodes": nodes}}],
            ) as api,
            patch.object(linear.Linear, "tokens", side_effect=AssertionError),
            patch.object(verification.host, "model", side_effect=AssertionError),
        ):
            result = self.fixture.cli("doctor", "--only", "delivery", status=status)
        self.assertEqual(
            [call.args[1] for call in api.call_args_list],
            [linear.IDENTITY, verification.SESSIONS],
        )
        for value in ("private-thread", OWNER, TEAM, SECRET, SIGNING):
            self.assertNotIn(value, result)
        return " ".join(result.split())

    def test_delivery_check_distinguishes_missing_webhooks_and_recent_rejections(self):
        self.first(True)
        with closing(state.connect(self.target.state)) as db:
            db.execute(
                "INSERT INTO rejected_session VALUES(1,1,403,'Unrelated old rejection.')"
            )
            output = self.session_check()
            self.assertIn("No accepted webhook", output)
            self.assertIn("/webhooks/linear", output)
            self.assertNotIn("Unrelated", output)
            self.assertIn("No matching session", self.session_check(issue=None))
            self.assertIn("allowed", self.session_check(creator={"id": OTHER}))
            self.assertIn(
                "Could not read agent sessions", self.session_check(createdAt=SECRET)
            )
            db.execute(
                "UPDATE rejected_session SET received=?,problem='Check team access.'",
                (CREATED.timestamp() + 1,),
            )
            self.assertIn("HTTP 403", self.session_check())
            self.assertIsNone(db.execute("SELECT * FROM inbox").fetchone())
            self.assertIsNone(db.execute("SELECT * FROM outbox").fetchone())

    def test_delivery_check_tracks_only_the_original_first_activity(self):
        config = self.first(True)
        with closing(state.connect(self.target.state)) as db:

            def receive(prompt):
                payload = event("private-thread", prompt=prompt)
                payload["agentSession"]["creatorId"] = OWNER
                payload["agentSession"]["issue"]["teamId"] = TEAM
                if prompt:
                    payload["agentActivity"]["userId"] = OWNER
                webhooks.accept(db, config, prompt or "first", payload)

            receive("early-followup")
            self.assertIn("No accepted webhook", self.session_check())
            receive(None)
            start = CREATED.timestamp()
            db.execute("UPDATE inbox SET received=?", (start + 1,))
            self.assertIn("First activity pending", self.session_check())
            db.execute("UPDATE outbox SET tries=1")
            self.assertIn("First activity retrying", self.session_check())
            db.execute("UPDATE outbox SET held=1")
            self.assertIn("First activity held", self.session_check())
            db.execute("UPDATE outbox SET held=0,remote=id,sent=?", (start + 13,))
            self.assertIn("ten-second deadline", self.session_check())
            db.execute("UPDATE inbox SET received=?", (start + 12,))
            self.assertIn("webhook retries", self.session_check())
            db.execute("UPDATE inbox SET received=?", (start + 1,))
            db.execute("UPDATE outbox SET sent=?", (start + 2,))
            result = self.session_check(status=0)
            self.assertIn("Webhook accepted after 1.0s", result)
            self.assertIn("First activity confirmed 1.0s later", result)

    def test_delivery_check_never_rotates_an_expired_token(self):
        self.first(True)
        with closing(state.connect(self.target.state)) as db:
            db.execute("UPDATE installation SET expires=0")
            with patch.object(linear.Linear, "post", side_effect=AssertionError):
                output = self.fixture.cli("doctor", "--only", "delivery", status=1)
            self.assertIn("Grant needs refresh", output)

    def test_stale_receiver_offers_reload_without_stopping_the_tunnel(self):
        target = self.target
        self.first(True)
        services = managed.Services(target)
        settings.save(services.record("receiver"), '{"config":"older"}')
        with (
            patch.object(managed.Services, "running", return_value=True),
            patch.object(managed.Services, "stop") as stop,
            patch.object(managed.Services, "receiver") as receiver,
            patch.object(managed.Services, "runtime") as runtime,
            patch.object(ui, "confirm", side_effect=[False, True]),
        ):
            current = operations.inspect(target)
            self.assertIn("reload", current.options())
            self.assertNotIn("test", current.options())
            control.perform(current, "reload")
            stop.assert_not_called()
            control.perform(current, "reload")
            self.assertEqual(
                [call.args[0] for call in stop.call_args_list], ["receiver", "runtime"]
            )
            receiver.assert_called_once()
            runtime.assert_called_once()

    def test_reload_after_update_keeps_the_tunnel_with_unchanged_settings(self):
        self.first(True)
        with (
            patch.object(managed.Services, "running", return_value=True),
            patch.object(managed.Services, "settings_current", return_value=True),
        ):
            current = operations.inspect(self.target)
        self.assertFalse(current.stale)
        self.assertIn("reload", current.options())
        change = operations.plan(current, operations.Action.RELOAD)
        self.assertEqual(change.restart, ("receiver", "runtime"))

    def test_grant_cannot_replace_an_existing_installation(self):
        config = self.first(True)
        grant = directory.Grant(
            "client",
            "other",
            "other",
            TEAM,
            ("new", "new", time.time() + 60),
            {TEAM: "team", OWNER: "user"},
        )
        write = Mock()
        with self.assertRaisesRegex(ValueError, "already exists"):
            grant.activate(self.target, config, write)
        write.assert_not_called()

    def test_editor_requires_consent_and_updates_the_allowed_list(self):
        self.first(True)
        current = operations.inspect(self.target)
        before = self.target.receiver.read_bytes()
        with (
            patch.object(
                directory, "installed", return_value={OWNER: "Alice", OTHER: "Bob"}
            ),
            patch(
                "click.termui.visible_prompt_func", side_effect=["2", "n", "1,2", "y"]
            ),
        ):
            wizard.permissions(current)
            self.assertEqual(before, self.target.receiver.read_bytes())
            wizard.permissions(current)
        self.assertEqual(managed.settings(self.target)[1].actors, {OWNER, OTHER})

    def test_signed_receipt_does_not_follow_another_route_or_secret(self):
        from dataclasses import replace

        current = replace(
            operations.inspect(self.prepared()),
            receiver=True,
            github=github_connection.Connection("owner/repo", "token", SIGN),
        )
        with patch.object(routing, "github_ping", return_value=True):
            self.assertTrue(github_setup.signed_route(current))
        self.assertIn("checked", routing.last_check(self.target, REDIRECT, SIGN))
        self.assertNotIn(SIGN, (self.target.state / "github-route.checked").read_text())
        self.assertIn(
            "needs verification", routing.last_check(self.target, REDIRECT, SECRET)
        )
        self.assertIn(
            "needs verification",
            routing.last_check(self.target, "https://other.example.org", SIGN),
        )

    def prepared(self):
        self.fixture.install_grant()
        return self.target

    def test_manifest_recovers_after_registration_without_another_key(self):
        target = self.prepared()
        config = managed.settings(target)[1]

        async def approve(target, config, organization, hook, show_link):
            return manifest.exchange(target, config, "one-use-code", hook)

        with (
            patch.object(manifest, "api", side_effect=[APP_RESPONSE, []]),
            patch.object(manifest, "register", side_effect=approve) as register,
            patch.object(manifest, "app_jwt", return_value="jwt"),
            patch(
                "click.termui.visible_prompt_func", side_effect=["", "", "y", "", "n"]
            ),
        ):
            with self.assertRaisesRegex(ValueError, "Resume"):
                github_setup.register_app(target, config)
            register.assert_awaited_once_with(
                target, config, "", HOOK, github_setup.registration_link
            )
            self.assertIn(INSTALL_URL, self.output.getvalue())
        marker = manifest.pending(target)
        self.assertEqual(marker.stat().st_mode & 0o777, 0o600)
        with (
            patch.object(manifest, "api", return_value=[{"app_id": 35, "id": 237}]),
            patch.object(manifest, "register", side_effect=AssertionError),
            patch.object(manifest, "app_jwt", return_value="jwt"),
            patch("click.termui.visible_prompt_func", return_value=""),
        ):
            app, sign = github_setup.register_app(target, config)
        self.assertEqual(app.installation, "237")
        self.assertEqual(self.output.getvalue().count(INSTALL_URL), 2)
        self.assertEqual(sign, SIGN)
        self.assertEqual(
            (target.state / "github-app-35.pem").stat().st_mode & 0o777, 0o600
        )
        with (
            patch.object(manifest, "api", return_value=[{"app_id": 35, "id": 237}]),
            patch.object(manifest, "register", side_effect=AssertionError),
            patch.object(manifest, "app_jwt", return_value="jwt"),
            patch.object(
                App,
                "verify",
                return_value=({"login": "someone", "type": "User", "id": 19}, 3),
            ),
            patch.object(github_connection.github_host, "prepare"),
            patch.object(github_connection.Connection, "runtime", return_value={}),
            patch.object(github_connection.host, "command", return_value={}),
            patch("click.termui.visible_prompt_func", side_effect=["", "", "y"]),
        ):
            github_setup.setup(target)
        self.assertIn("Resume GitHub App installation", self.output.getvalue())
        self.assertFalse(marker.exists())
        saved = github_connection.load(target)
        self.assertEqual(saved.repo, "someone/*")
        self.assertEqual(saved.signing, SIGN)
        self.assertEqual(saved.app, app)
        self.assertEqual(saved.reviewer, "19")

    def test_feedback_repair_checks_consent_and_never_posts_a_signing_secret(self):
        target = self.prepared()
        app = App("35", "237", "unused")
        gh = github_connection.Connection("example/*", "", SIGN, app, "14")
        settings.save(target.github, settings.render("", gh.values()))
        with (
            patch.object(managed.Services, "running", return_value=True),
            patch.object(managed.Services, "settings_current", return_value=True),
            patch.object(App, "jwt", return_value="jwt"),
            patch.object(
                verification,
                "api",
                side_effect=[
                    {"url": "old"},
                    {"url": "old"},
                    {"url": HOOK},
                    {"events": manifest.EVENTS},
                ],
            ) as reads,
            patch.object(operations, "api", return_value={"url": HOOK}) as writes,
            patch.object(ui, "confirm", side_effect=[False, True]),
            patch.object(routing, "github_ping", return_value=True),
        ):
            current = operations.inspect(target)
            control.feedback(current)
            writes.assert_not_called()
            self.assertEqual(reads.call_count, 1)
            control.feedback(current)
            writes.assert_called_once_with(
                "jwt", "/app/hook/config", {"url": HOOK}, method="PATCH"
            )
            self.assertEqual(reads.call_count, 4)

    def test_funnel_recommendation_is_read_only(self):
        with (
            patch.object(
                funnel, "address", return_value="https://test.ts.net/oauth/callback"
            ),
            patch.object(funnel, "configured", return_value=False),
            patch.object(funnel, "supports_socket", return_value=True),
            patch.object(funnel, "sudo") as sudo,
        ):
            self.assertTrue(funnel.available(self.target))
            sudo.assert_not_called()

    def test_failed_grant_check_does_not_skip_github(self):
        t = self.prepared()
        inspection = operations.inspect(t)
        from dataclasses import replace

        gh = github_connection.Connection("owner/repo", "token")
        with (
            patch.object(directory, "installed", side_effect=ValueError("reconnect")),
            patch.object(
                github_connection, "verify_account", return_value=("u", "repo")
            ) as verify,
        ):
            results = operations.verify(replace(inspection, github=gh))
            self.assertIn(
                "reconnect", [result.detail for result in results if not result.ok]
            )
            self.assertTrue(
                next(
                    result.ok
                    for result in results
                    if result.name == operations.Probe.GITHUB
                )
            )
            verify.assert_awaited_once()
