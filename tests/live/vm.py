"""Use the guest's mounted skill on both sides of the actual runtime restart."""

import asyncio
import json

import guest_boot
from evidence import measurements
from test_clarification import BRIEF, DECISION, Clarifications
from test_runtime import TURN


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
        if body == self.brief:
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
    async def asyncSetUp(self):
        await super().asyncSetUp()
        del self.env["ANSI_SHELL_CONTROLLER"]
        boot = self.root / "boot"
        await asyncio.to_thread(guest_boot.prepare, boot)
        self.env["MINIMAL_VM_KERNEL"] = str(boot / "vmlinuz")
        self.env["MINIMAL_VM_INITRD"] = str(boot / "initramfs.cpio.gz")
        measurements["linux_boot"] = "v0.10.0 with single-open virtio console"
        self.filter_override = None  # The guest must stage the wait, never the SDK.

    async def test_restart_releases_worker_and_later_followup_still_routes(self):
        try:
            await super().test_restart_releases_worker_and_later_followup_still_routes()
        finally:
            if self.command_error:
                self.fail(self.command_error)
        self.assertEqual(self.executed, ["wait", "resume"])
