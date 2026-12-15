"""Destructive installation drill, only on the fresh GitHub-hosted guest job."""

import asyncio
import json
import os
import subprocess
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fixture import event, reply
from host_proxy import proxy
from test_clarification import DECISION
from test_patch import BRIEF, PatchFixture
from test_runtime import TURN, RuntimeExample
from test_work_log import BRIEF_EDIT
from vm import GuestTools

CURRENT = Path("/opt/ansi-linear/current")
ADMIN = CURRENT / "deploy/as-host"
DATA = Path("/var/lib/ansi-linear")
RECEIVER, RUNTIME = "ansi-linear-receiver", "ansi-linear-runtime"


def sudo(*command, data=None, check=True, stderr=None):
    return subprocess.run(
        ["sudo", "-n", *command],
        input=data,
        stdout=subprocess.PIPE,
        stderr=stderr,
        check=check,
        timeout=100,
    )


class Services(GuestTools, PatchFixture, RuntimeExample):
    brief = BRIEF

    async def asyncSetUp(self):
        if (
            os.getenv("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.getenv("GITHUB_ACTIONS") != "true"
        ):
            self.fail("Use only on the disposable hosted runner")
        await super().asyncSetUp()
        await self.client.close()
        # Redirect only this throwaway Python installation. Production has no API override.
        (module,) = CURRENT.glob(
            ".venv/lib/python*/site-packages/ansi_coworker/bridge/linear.py"
        )
        url = str(self.api.make_url("")).rstrip("/")
        self.assertIn('API = "https://api.linear.app"', module.read_text())
        sudo("sed", "-i", f"s|https://api.linear.app|{url}|g", module)
        sudo(
            "sed",
            "-i",
            "-E",
            f"s#^(STORAGE|ASSETS) = .*#\\1 = {{{self.origin!r}}}#",
            module.parents[2] / "coworker_packing/artifacts.py",
        )
        settings = f"""LINEAR_CLIENT_ID=client
LINEAR_CLIENT_SECRET={self.config.secret}
LINEAR_WEBHOOK_SECRET={self.config.signing}
LINEAR_REDIRECT_URI={self.config.redirect}
LINEAR_TEAM_ID=team
LINEAR_ACTOR_IDS=human
"""
        sudo("tee", "/etc/ansi-linear/receiver.env", data=settings.encode())
        self.addCleanup(sudo, "systemctl", "stop", RECEIVER, RUNTIME)
        self.client = await proxy(self, "127.0.0.1:8787")

    def install_model(self):
        models = Path(self.env["HOME"]) / ".ansi/models.toml"
        sudo(
            "install",
            "-m",
            "0600",
            "-o",
            "ansi-linear",
            models,
            DATA / "profile/.ansi/models.toml",
        )

    async def diagnostic(self, role, check, message):
        result = await asyncio.to_thread(
            sudo, ADMIN, role, "preflight", check, check=False, stderr=subprocess.PIPE
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(message, result.stderr)

    async def admin(self, *args, check=True):
        result = await asyncio.to_thread(sudo, ADMIN, *args, check=check)
        return result.stdout

    async def ansi(self, *args):
        if not hasattr(self, "commands"):
            return await super().ansi(*args)
        return await self.admin("local", "ansi", *args)

    async def stage_wait(self, trigger):
        # This profile stages the wait with the mounted guest command.
        self.assertEqual(self.executed, ["wait"], self.command_error)

    async def answer(self, trigger):
        if TURN["messages"](trigger)[0].get("mode") == "advice":
            return {"body": "The CLI prints nothing for an empty list."}
        return await super().answer(trigger)

    async def status(self, wait=False):
        async with asyncio.timeout(60):
            while True:
                report = json.loads(
                    await self.admin("local", "ansi-coworker", "health", check=False)
                )
                if not wait or not (
                    report["alerts"] or report["deliveries"]["pending"]
                ):
                    return report
                await asyncio.sleep(0.2)

    async def activity(self, kind, thread="thread"):
        post, key, when = await asyncio.wait_for(self.received.get(), 300)
        if post["content"]["type"] == "error" and kind != "error":
            # Only fixed host diagnostics from the synthetic packing-list job.
            if self.finished and not self.finished[-1]["passed"]:
                self.fail(self.finished[-1]["body"])
            self.fail(
                f"Patch failed after {len(self.work)} jobs and {self.signatures} upload requests"
            )
        self.assertEqual(post["content"]["type"], kind, self.command_error)
        self.assertEqual(post["agentSessionId"], thread)
        await self.status(wait=True)
        return post["content"]["body"], key, when

    async def test_host(self):
        await self.diagnostic("runtime", "runtime", b"configure one default model")
        self.install_model()
        await self.admin("runtime", "preflight", "runtime", "--probe-model")
        sudo("systemctl", "enable", "--now", RECEIVER)
        async with asyncio.timeout(20):
            while (await self.client.get("/oauth/callback")).status != 400:
                await asyncio.sleep(0.1)
        link = await self.admin("receiver", "ansi-coworker", "authorize")
        params = parse_qs(urlsplit(link.decode().strip()).query)
        self.challenge = params["code_challenge"][0]
        async with self.client.get(
            "/oauth/callback", params={"state": params["state"][0], "code": "fixture"}
        ) as response:
            self.assertEqual(response.status, 200)
        await self.diagnostic("receiver", "running", b"liaison-listener disconnected")
        sudo("systemctl", "stop", RECEIVER)
        self.base = CURRENT.resolve().name
        mapping = (
            "--in-progress",
            "Building",
            "--in-review",
            "Ready to check",
            "--needs-input",
            "Blocked",
            "--work-log",
            "--sample-project",
            "project",
            "--sample-repo",
            str(DATA / "sample.git"),
            "--sample-base",
            self.base,
        )
        for action in ("--dry-run", "--apply"):
            preview = await self.admin(
                "receiver", "ansi-coworker", "workflow", action, *mapping
            )
            self.assertIn(self.base.encode(), preview)
        sudo("systemctl", "start", RECEIVER)
        sudo("systemctl", "enable", "--now", RUNTIME)
        await self.status(wait=True)
        await self.admin("receiver", "preflight", "running")
        pid = (
            sudo("systemctl", "show", RUNTIME, "-p", "MainPID", "--value")
            .stdout.decode()
            .strip()
        )
        env = sudo("cat", f"/proc/{pid}/environ").stdout
        self.assertFalse(
            self.config.secret.encode() in env or self.config.signing.encode() in env
        )
        for path in (
            DATA / "state/bridge.sqlite",
            "/etc/ansi-linear/receiver.env",
            DATA / "profile/.ansi/models.toml",
        ):
            self.assertNotEqual(
                sudo("-u", "nobody", "test", "-r", path, check=False).returncode, 0
            )
        sockets = sudo("ss", "-H", "-ltnp").stdout
        self.assertIn(b"127.0.0.1:8787", sockets)
        self.assertEqual(sockets.count(b":8787 "), 1)
        self.assertNotIn(f"pid={pid},".encode(), sockets)
        self.assertNotIn(b'"ansi-runtime"', sockets)
        await self.ask()
        self.assertEqual((await self.status())["work"]["parked"], 1)
        self.issue["description"] = self.issue["description"].replace(
            "Original brief", BRIEF_EDIT
        )
        sudo("systemctl", "stop", RUNTIME, RECEIVER)
        sudo("install", "-d", "-m", "0700", "-o", "ansi-linear", DATA / "drill")
        backup, clone = DATA / "drill/backup", DATA / "drill/clone"
        await self.admin("local", "snapshot", "backup", backup)
        await self.admin("local", "snapshot", "restore", backup, clone)
        copy = json.loads(await self.admin("local", "snapshot", "inspect", clone))
        self.assertEqual((copy["parked"], copy["delivery"]), (1, "disabled"))
        sudo("systemctl", "start", RECEIVER)
        async with asyncio.timeout(15):
            while (await self.status())["receiver"] != "running":
                await asyncio.sleep(0.1)
        mention = event("other", "different")
        mention["agentSession"]["sourceCommentId"] = "mention"
        async with asyncio.timeout(10):
            await asyncio.wait_for(self.deliver(mention), 5)
            post, _, _ = await self.received.get()
        self.assertEqual(post["content"]["type"], "thought")
        self.assertEqual(post["agentSessionId"], "other")
        self.assertEqual((await self.status())["work"]["pending_inbox"], 1)
        sudo("systemctl", "start", RUNTIME)
        await self.activity("response", "other")
        self.assertEqual((await self.status())["work"]["parked"], 1)
        await self.deliver(reply(DECISION), "decision")
        await self.deliver(reply(DECISION), "decision")
        await self.activity("thought")
        await self.review()
        self.assertIn(BRIEF_EDIT, self.issue["description"])
        self.assertEqual(len(self.puts), 1)
        await self.admin("receiver", "preflight", "running")
        self.assertEqual(self.executed, ["wait", "resume"], self.command_error)
        self.assertEqual(
            self.turns[:3], ["session:thread", "session:other", "prompt:decision"]
        )
        self.assertEqual(len(self.calls), 6)
        report = json.loads(await self.admin("local", "receipts"))
        self.assertEqual((report["pending"], report["unresolved"]), (0, 0))
        question, mention, decision = report["requests"]
        self.assertNotEqual(question["thread"], mention["thread"])
        self.assertEqual(question["thread"], decision["thread"])
        self.assertTrue(decision["resumed"])
        self.assertEqual(
            [a["kind"] for a in decision["activities"]], ["thought", "response"]
        )
        sudo("systemctl", "disable", "--now", RUNTIME, RECEIVER)
        await self.admin("receiver", "ansi-coworker", "uninstall")
        self.assertEqual((await self.status())["access"], "revoked")


if __name__ == "__main__":
    unittest.main(defaultTest="Services.test_host", verbosity=2)
