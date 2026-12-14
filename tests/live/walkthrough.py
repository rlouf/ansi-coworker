"""A local Linear and model fixture with real ansi, Git and sandbox checks."""

import asyncio
import json

from fixture import event
from test_clarification import DECISION, QUESTION
from test_patch import BRIEF, PatchFixture
from test_runtime import TURN, RuntimeExample

from ansi_linear.bridge import state

ANSWER = "Nothing. The loop in packlist.py prints one line per item."


class PackingList(PatchFixture, RuntimeExample):
    async def answer(self, trigger):
        message = TURN["messages"](trigger)[0]
        if message.get("mode") == "advice":
            return {"body": ANSWER}
        return await super().answer(trigger)

    async def test_conversation(self):
        print(
            "\nLocal Linear and model fixtures. Real ansi, SQLite, Bubblewrap and Git."
        )
        async with self.runtime():
            mention = event("advice")
            mention["agentSession"]["sourceCommentId"] = "mention"
            print(f"You  @ansi {mention['promptContext']}")
            await self.deliver(mention)
            await self.activity("thought", "advice")
            answer, _, _ = await self.activity("response", "advice")
            self.assertEqual(answer, ANSWER)
            self.assertFalse(self.writes or self.edits or self.work or self.puts)
            self.assertFalse(self.git("status", "--porcelain"))
            print(f"ansi  {answer}")
            print("Checked  No board or repository changes.")

            print(f"\nYou delegated  {BRIEF}")
            await self.ask()
            async with asyncio.timeout(5):
                while "input" not in self.issue["labelIds"]:
                    await asyncio.sleep(0.02)
            self.assertEqual(self.issue["state"]["id"], "active")
            print(f"ansi  {QUESTION}")
            print("Checked  In progress with a blocker. Restarting both processes.")

        await self.client.close()
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        async with self.runtime():
            sessions = json.loads(await self.ansi("ls", "--json"))
            self.assertTrue(
                any(s.get("waiting_on") == "linear.reply" for s in sessions)
            )
            print(f"\nYou replied  {DECISION}")
            await self.decide()
            await self.review()
            self.assertEqual(len(self.puts), 1)
            self.assertNotIn("input", self.issue["labelIds"])
            self.assertIn("Empty JSON lists produce []", self.issue["description"])
            self.assertFalse(any(w.get("stateId") == "done" for w in self.writes))
            print("Checked  Tests passed. One private patch. Ready for human review.")
            print(self.git("apply", "--stat", "packing-list.patch").decode().rstrip())
            print("Checked  The patch digest matches and git apply --check passed.")
