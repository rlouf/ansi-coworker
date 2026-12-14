"""Use the guest's mounted skill on both sides of the actual runtime restart."""

import asyncio
import json
import sys
from dataclasses import replace
from uuid import uuid4

from evidence import measurements
from fixture import event
from test_clarification import BRIEF, DECISION, Clarifications
from test_repositories import command, install_git_fixture
from test_runtime import TURN, WORKSPACE, RuntimeExample


class GuestTools:
    brief = BRIEF
    # Allow for the release's cold kernel and OCI image preparation.
    start_timeout = activity_timeout = 600

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.commands = {}
        self.executed = []
        self.command_error = None

    async def respond(self, trigger):
        body = TURN["messages"](trigger)[0].get("body")
        if trigger["payload"].get("pr_target") == "sample/example":
            name, expected = "git", "https://github.com/sample/example/pull/44"
            command = (
                'test -z "$GITHUB_APP_PRIVATE_KEY_PATH$GITHUB_PERSONAL_ACCESS_TOKEN"'
                " && checkout=$(github-work clone sample/example)"
                ' && cd "${checkout%% *}" && test "$(cat greeting)" = hello'
                " && echo hi > greeting && github-work pr sample/example Greet greeting"
            )
        elif body == self.brief:
            name, command, expected = "wait", "linear-turn --wait", None
        elif body == DECISION:
            name, command, expected = "resume", "linear-turn", DECISION
        else:
            return await super().respond(trigger)
        # Fail the real tool call if host state or receiver secrets reach the VM.
        command = (
            'test -z "$LINEAR_CLIENT_SECRET$LINEAR_WEBHOOK_SECRET$ANSI_LINEAR_STATE_DIR"'
            " && test ! -e /etc/ansi-linear/receiver.env"
            " && test ! -e /var/lib/ansi-linear/state/bridge.sqlite && " + command
        )
        self.commands[name] = (trigger, expected)
        return self.chunk(
            tool_calls=[
                {
                    "index": 0,
                    "id": name,
                    "type": "function",
                    "function": {
                        "name": "bash",
                        "arguments": json.dumps({"command": command}),
                    },
                }
            ]
        )

    async def model(self, request):
        last = (await request.json())["messages"][-1]
        if last["role"] != "tool":
            return await super().model(request)
        name = last["tool_call_id"]
        trigger, expected = self.commands[name]
        if "exit 0" in last["content"] and (
            expected is None or expected in last["content"]
        ):
            self.executed.append(name)
        else:
            # A failed shell launch may render only a meter in the model
            # prompt. Surface the tool error without causing model retries.
            self.command_error = f"{name} did not return the expected output"
            for line in (
                await self.ansi("events", "--type", "ansi.tool_call.failed", "--json")
            ).splitlines():
                event = json.loads(line)
                if event["payload"]["tool_call_id"] == name:
                    error = event["payload"]["result"]["error"]
                    self.command_error = f"{name} failed: {error['message'][:400]}"
        return await super().respond(trigger)


class Guest(GuestTools, Clarifications):
    async def prepare_runtime(self, home):
        # Use the actual installed workspace, plugin and boot files.
        # The listener still targets the test's isolated loopback receiver.
        (home / ".ansi/models.toml").chmod(0o600)
        config = home / "settings.toml"
        config.write_text(
            'endpoint = "https://ansi.example.org"\nclient_id = "client"\n'
            f'team_id = "{uuid4()}"\nactor_ids = ["{uuid4()}"]\n'
        )
        env = {
            "PATH": self.env["PATH"],
            "HOME": str(home),
            "LINEAR_CLIENT_SECRET": self.config.secret,
            "LINEAR_WEBHOOK_SECRET": self.config.signing,
        }
        for expected in (b"Host prepared", b"Nothing changed"):
            process = await asyncio.create_subprocess_exec(
                "ansi-coworker",
                "setup",
                "--config",
                config,
                "--apply",
                cwd=WORKSPACE.parent,
                env=env,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            output, _ = await asyncio.wait_for(process.communicate(), 120)
            for value in (self.config.secret, self.config.signing):
                if value.encode() in output:
                    self.fail("Installer disclosed a secret")
            self.assertEqual(process.returncode, 0, output)
            self.assertIn(expected, output)
        data = home / ".local/share/ansi-coworker"
        self.env["ANSI_LINEAR_WORKSPACE"] = str(data / "work/live")
        self.env["ANSI_SHELL_WORKSPACE_ROOT"] = str(data / "work")
        boot = data / "boot-v0.10.0"
        self.env["MINIMAL_VM_KERNEL"] = str(boot / "vmlinuz")
        self.env["MINIMAL_VM_INITRD"] = str(boot / "initramfs.cpio.gz")
        del self.env["ANSI_SHELL_CONTROLLER"]
        measurements["setup"] = "installed once and reused on second run"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        measurements["linux_boot"] = (
            "v0.10.0 on vfkit"
            if sys.platform == "darwin"
            else "v0.10.0 with single-open virtio console"
        )
        self.filter_override = None  # The guest must stage the wait, never the SDK.

    async def test_restart_releases_worker_and_later_followup_still_routes(self):
        try:
            await super().test_restart_releases_worker_and_later_followup_still_routes()
        finally:
            if self.command_error:
                self.fail(self.command_error)
        self.assertEqual(self.executed, ["wait", "resume"])


class GitGuest(GuestTools, RuntimeExample):
    prepare_runtime = Guest.prepare_runtime

    async def answer(self, trigger):
        self.assertEqual(trigger["payload"]["body"], "/pr sample/example hello")
        return {"body": "Updated the greeting."}

    async def test_real_guest_checkout_and_draft(self):
        await install_git_fixture(self)
        await self.client.close()
        self.config = replace(self.config, git_installation="2")
        await self.start_receiver()
        data = event()
        data["agentSession"]["comment"] = {
            "userId": "human",
            "body": "/pr sample/example hello",
        }
        async with self.runtime():
            await self.deliver(data)
            await self.activity("thought")
            body, _, _ = await self.activity("response")
        self.assertIsNone(self.command_error)
        self.assertIn("https://github.com/sample/example/pull/44", body)
        head = self.db.execute("SELECT head FROM repo_changes").fetchone()[0]
        self.assertEqual(
            command(self.root / "example", "show", head + ":greeting"), "hi"
        )
