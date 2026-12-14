"""A local Linear and model fixture with real ansi, Git and sandbox checks."""

import asyncio
import json

import receipts
import smoke
from evidence import measurements
from fixture import FOLLOWUP, event, reply
from test_clarification import DECISION, QUESTION
from test_patch import BRIEF, PatchFixture
from test_runtime import TURN, RuntimeExample
from test_work_log import BRIEF_EDIT

from ansi_coworker.bridge import state

ANSWER = "Nothing. The loop in packlist.py prints one line per item."


class PackingList(PatchFixture, RuntimeExample):
    async def answer(self, trigger):
        message = TURN["messages"](trigger)[0]
        if message.get("mode") == "advice":
            if message["body"] == FOLLOWUP:
                return {"body": "No. There is no newline either."}
            return {"body": ANSWER}
        return await super().answer(trigger)

    async def waiting(self):
        sessions = json.loads(await self.ansi("ls", "--json"))
        (session,) = [s for s in sessions if s.get("waiting_on") == "linear.reply"]
        self.assertEqual(session["id"], "agent/liaison/linear-org-issue")
        (question,) = self.db.execute(
            "SELECT handle FROM questions WHERE reply IS NULL"
        )
        return question["handle"]

    async def test_conversation(self):
        print(
            "\nLocal Linear and model fixtures. Real ansi, SQLite, Bubblewrap and Git."
        )
        async with self.runtime():
            mention = event("advice")
            mention["agentSession"]["sourceCommentId"] = "mention"
            print(f"You  @ansi {mention['promptContext']}")
            await self.deliver(mention, "mention")
            await self.activity("thought", "advice")
            answer, _, _ = await self.activity("response", "advice")
            self.assertEqual(answer, ANSWER)
            print(f"ansi  {answer}")
            print(f"You  {FOLLOWUP}")
            await self.deliver(reply(FOLLOWUP, "more", "advice"), "followup")
            answer, _, _ = await self.activity("response", "advice")
            self.assertIn("no newline", answer)
            print(f"ansi  {answer}")
            self.assertTrue(await smoke.verify(self.root, "mention", "followup"))
            self.assertFalse(self.writes or self.edits or self.work or self.puts)
            self.assertFalse(self.git("status", "--porcelain"))
            print("Checked  No board or repository changes.")

            print(f"\nYou delegated  {BRIEF}")
            self.issue["assignee"] = {"id": "human"}
            await self.ask()
            async with asyncio.timeout(5):
                while "input" not in self.issue["labelIds"] or not self.edits:
                    await asyncio.sleep(0.02)
            self.assertEqual(self.issue["state"]["id"], "active")
            handle = await self.waiting()
            self.issue["description"] = self.issue["description"].replace(
                "Original brief", BRIEF_EDIT
            )
            print(f"ansi  {QUESTION}")
            print("Checked  In progress with a blocker. Restarting both processes.")

        await self.client.close()
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        async with self.runtime():
            self.assertEqual(await self.waiting(), handle)
            print(f"\nYou replied  {DECISION}")
            decision = reply(DECISION)
            await self.deliver(decision, "decision")
            await self.deliver(decision, "decision")
            await self.deliver(decision, "retry")
            await self.activity("thought")
            await self.review()
            self.assertEqual([job["reply"] for job in self.work], [DECISION])
            self.assertEqual(len(self.puts), 1)
            self.assertEqual(self.issue["labelIds"], ["existing"])
            self.assertIn(BRIEF_EDIT, self.issue["description"])
            self.assertIn("Empty JSON lists produce []", self.issue["description"])
            self.assertEqual(self.issue["assignee"], {"id": "human"})
            self.assertEqual(
                [w["stateId"] for w in self.writes if "stateId" in w],
                ["active", "verify"],
            )
            async with asyncio.timeout(5):
                while self.db.execute("SELECT 1 FROM delivery_queue").fetchone():
                    await asyncio.sleep(0.02)
            report = receipts.snapshot(self.root)
            requests = report["requests"]
            self.assertEqual([r["thread"] for r in requests], [1, 1, 2, 2])
            self.assertEqual([r["deliveries"] for r in requests], [1, 1, 1, 2])
            self.assertEqual(
                [r["resumed"] for r in requests], [False, False, False, True]
            )
            self.assertEqual(
                [[a["kind"] for a in r["activities"]] for r in requests],
                [
                    ["thought", "response"],
                    ["response"],
                    ["thought", "elicitation"],
                    ["thought", "response"],
                ],
            )
            self.assertEqual(len(self.calls), 7)
            self.assertEqual(report["unresolved"], 0)
            measurements["receipts"] = report
            print(
                "Checked  Same wait, one resume after two replays. Human edits and owner preserved."
            )
            print("Checked  Tests passed. One private patch. Ready for human review.")
            print(self.git("apply", "--stat", "packing-list.patch").decode().rstrip())
            print("Checked  The patch digest matches and git apply --check passed.")
