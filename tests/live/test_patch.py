"""Signed conversations with the actual listener and sandbox, and loopback storage."""

import asyncio
import hashlib
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from fixture import event, reply
from test_clarification import DECISION, QUESTION
from test_runtime import TURN, WORKSPACE, RuntimeExample
from test_stop import stop
from test_work_log import AGREED, PLAN, LogBoard

from ansi_coworker.bridge import state, workflow
import coworker_packing as packing_list
from ansi_coworker.bridge.linear import Failure
from coworker_packing import artifacts
from coworker_packing import worker as packing

SAMPLE = WORKSPACE.parent / packing.DIRECTORY
ORIGINAL = (SAMPLE / "packlist.py").read_text()
SOURCE = ORIGINAL.replace("import sys", "import json\nimport sys").replace(
    "    for item in items:",
    """    if items[:1] == ["--json"]:
        print(json.dumps(items[1:], ensure_ascii=False))
        return
    for item in items:""",
)
TESTS = """import json
import subprocess
import sys
import unittest


class JsonTest(unittest.TestCase):
    def test_roundtrip(self):
        for items in ([], ["café", "帽子", "café"]):
            result = subprocess.check_output([sys.executable, "packlist.py", "--json", *items])
            self.assertEqual(json.loads(result), items)
"""
BRIEF = "Add --json to the packing list. Ask me about empty input."
IMPLEMENT = {
    "outcome": "implement",
    "body": "Implement the agreed change.",
    "empty": "array",
}


class PatchFixture(LogBoard):
    workspace = WORKSPACE.parent / "examples/packing/live"

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.issue["project"] = {"id": "project"}
        self.work, self.finished, self.puts = [], [], []
        self.initial = None
        self.signatures = 0
        self.leave_project = self.lose_upload = False
        self.pending, self.release = asyncio.Event(), asyncio.Event()
        self.release.set()
        self.source, self.tests = SOURCE, TESTS

        app = web.Application()
        app.router.add_put("/patch/{id}", self.store)
        app.router.add_get("/patch/{id}", self.download)
        storage = TestServer(app)
        await storage.start_server()
        self.addAsyncCleanup(storage.close)
        self.origin = str(storage.make_url("")).rstrip("/")
        for setting in ("STORAGE", "ASSETS"):
            self.enterContext(patch.object(artifacts, setting, {self.origin}))

        self.repo = self.root / "sample"
        self.sample = self.repo / packing.DIRECTORY
        self.sample.mkdir(parents=True)
        for name in packing.FILES:
            shutil.copyfile(SAMPLE / name, self.sample / name)
        self.git("init", "--quiet")
        self.git("add", "examples")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "Fresh sample",
        )
        self.base = self.git("rev-parse", "HEAD").decode().strip()
        self.profile = {
            "sample_project": "project",
            "sample_repo": self.repo,
            "work_log": True,
        }
        await self.setup_board(**self.profile)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args])

    async def store(self, request):
        self.assertNotIn("Authorization", request.headers)
        self.assertEqual(request.query.get("signed"), "private")
        self.assertEqual(request.headers["x-test"], "expected")
        self.assertEqual(request.content_type, "text/plain")
        self.puts.append(await request.read())
        if self.lose_upload:
            raise web.HTTPServiceUnavailable()
        return web.Response(status=200)

    async def download(self, request):
        if request.headers.get("Authorization") != "Bearer reviewer":
            raise web.HTTPUnauthorized()
        return web.Response(body=self.puts[int(request.match_info["id"]) - 1])

    async def graphql(self, request):
        body = await request.json()
        query, args = body["query"], body["variables"]
        if query == packing_list.PROJECT:
            result = {
                "project": {"id": "project", "teams": {"nodes": [{"id": "team"}]}}
            }
        elif query == artifacts.UPLOAD:
            self.signatures += 1
            self.assertEqual(args["filename"], "packing-list.patch")
            url = self.origin + f"/patch/{self.signatures}"
            file = {
                "size": args["size"],
                "contentType": "text/plain",
                "uploadUrl": url + "?signed=private",
                "assetUrl": url,
                "headers": [{"key": "x-test", "value": "expected"}],
            }
            result = {"fileUpload": {"success": True, "uploadFile": file}}
            if self.leave_project:
                self.issue["project"] = None
        elif query == workflow.CURRENT and args["thread"] == "second":
            result = {
                "agentSession": dict(self.session, id="second", issue=self.second)
            }
        elif query == workflow.UPDATE and args["id"] == "other":
            if status := args["input"].get("stateId"):
                self.second["state"] = next(s for s in self.states if s["id"] == status)
            result = {"issueUpdate": {"success": True, "issue": {"id": "other"}}}
        else:
            return await super().graphql(request)
        return web.json_response({"data": result})

    async def answer(self, trigger):
        data = TURN["messages"](trigger)[0]
        if trigger["type"] == "packing.request":
            self.work.append(data)
            if data["issue_id"] == "other":
                return {"source": SOURCE + "\n# Second issue\n", "tests": TESTS}
            self.pending.set()
            await asyncio.wait_for(self.release.wait(), 25)
            return {"source": self.source, "tests": self.tests}
        if trigger["type"] == "work.finished":
            self.finished.append(data)
            return {"body": "Review how the flag interacts with item names."}
        if data.get("sample_patch") == "ask":
            if self.initial:
                return self.initial
            await self.stage_wait(trigger)
            return {"body": QUESTION, "outcome": "question", "work_log": PLAN}
        if data.get("sample_patch") == "decision":
            return dict(IMPLEMENT, work_log=AGREED)
        if data.get("sample_patch") == "revision":
            return {"outcome": "implement", "body": "Apply the revision."}
        return IMPLEMENT

    async def ask(self):
        await self.deliver(dict(event(), promptContext=BRIEF))
        await self.activity("thought")
        body, _, _ = await self.activity("elicitation")
        if self.profile.get("draft_pr"):
            self.assertTrue(body.startswith(QUESTION))
            self.assertIn(self.config.github.repo, body)
            self.assertIn("draft PR", body)
        else:
            self.assertEqual(body, QUESTION)
        self.assertEqual(self.work, [])

    async def decide(self):
        await self.deliver(reply(DECISION))
        await self.activity("thought")

    async def review(self):
        report, _, _ = await self.activity("response")
        async with asyncio.timeout(6):
            while self.issue["state"]["id"] != "verify":
                await asyncio.sleep(0.02)
        self.assertIn(self.base, report)
        link = report.split("[Download the patch](<", 1)[1].split(">)", 1)[0]
        self.assertEqual(link, self.origin + f"/patch/{len(self.puts)}")
        async with ClientSession() as reviewer:
            async with reviewer.get(link) as anonymous:
                self.assertEqual(anonymous.status, 401)
            async with reviewer.get(
                link, headers={"Authorization": "Bearer reviewer"}
            ) as response:
                self.assertEqual(response.status, 200)
                downloaded = await response.read()
        self.assertIn(hashlib.sha256(downloaded).hexdigest(), report)
        self.assertIn(packing.COMMAND, report)
        self.assertNotIn("signed=private", report)
        self.assertIn("patch", self.issue["description"])
        self.assertTrue(self.finished[-1]["passed"])
        self.assertEqual(self.finished[-1]["work_id"], self.work[-1]["work_id"])
        path = self.repo / "packing-list.patch"
        path.write_bytes(downloaded)
        self.git("apply", "--check", str(path))


@unittest.skipUnless(shutil.which("bwrap"), "Requires Linux and Bubblewrap")
class PatchExample(PatchFixture, RuntimeExample):
    pass


class Patches(PatchExample):
    async def test_restart_review_and_revise_against_original_base(self):
        (self.sample / "packlist.py").write_text("Local edit")
        async with self.runtime():
            await self.ask()
        await self.client.close()
        self.db.close()
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        await self.start_receiver()
        async with self.runtime():
            await self.decide()
            await asyncio.wait_for(self.pending.wait(), 8)
            self.assertEqual(self.work[0]["source"], ORIGINAL)
            self.assertEqual(self.work[0]["reply"], DECISION)
            self.assertEqual(self.work[0]["brief"], BRIEF)
            self.assertEqual((self.sample / "packlist.py").read_text(), "Local edit")
            self.git("restore", "examples")
            await self.review()
            self.source += "\n# JSON mode reserves the first argument.\n"
            await self.deliver(reply("Document the flag.", activity="revision"))
            await self.activity("thought")
            await self.review()
            self.assertEqual(self.work[1]["source"], SOURCE)
            self.assertEqual(self.work[1]["tests"], TESTS)
            self.assertEqual(self.work[1]["empty"], "array")
            self.assertEqual(len(self.puts), 2)
            self.git("apply", "packing-list.patch")
            self.assertEqual((self.sample / "packlist.py").read_text(), self.source)
            self.assertEqual((self.sample / "test_json.py").read_text(), TESTS)
            self.assertEqual(
                (self.sample / "test_packlist.py").read_bytes(),
                (SAMPLE / "test_packlist.py").read_bytes(),
            )

    async def test_two_delegations_and_a_mention_while_the_first_worker_is_busy(self):
        await self.setup_board(**dict(self.profile, work_log=False, needs_input=None))
        grant = dict(self.issue["history"]["nodes"][0], id="handoff-2")
        self.second = dict(
            self.issue,
            id="other",
            history={"nodes": [grant], "pageInfo": {"hasNextPage": False}},
        )
        self.release.clear()
        async with self.runtime():
            try:
                await self.ask()
                await self.decide()
                await asyncio.wait_for(self.pending.wait(), 8)
                mention = event("mention")
                mention["agentSession"]["sourceCommentId"] = "comment"
                await self.deliver(mention)
                await self.activity("thought", "mention")
                await self.activity("error", "mention")
                self.assertEqual(len(self.work), 1)

                await self.deliver(
                    dict(event("second", "other"), promptContext="Add JSON too")
                )
                await self.activity("thought", "second")
                await self.activity("elicitation", "second")
                answer = reply(DECISION, "decision2", "second")
                answer["agentSession"].update(
                    issueId="other", issue={"id": "other", "teamId": "team"}
                )
                await self.deliver(answer)
                await self.activity("thought", "second")
                await self.activity("response", "second")
                self.assertIn(b"Second issue", self.puts[0])
                self.assertEqual(self.issue["state"]["id"], "active")
                self.assertEqual(self.work[1]["source"], ORIGINAL)
                self.assertNotEqual(self.work[0]["work_id"], self.work[1]["work_id"])
            finally:
                self.release.set()
            await self.activity("response")
            self.assertEqual(len(self.puts), 2)
            self.assertNotIn(b"Second issue", self.puts[1])
            self.assertEqual((self.sample / "packlist.py").read_text(), ORIGINAL)

    async def test_cannot_skip_human_decision_or_claim_review_without_a_patch(self):
        async with self.runtime():
            self.initial = IMPLEMENT
            await self.deliver(event())
            await self.activity("thought")
            await self.activity("error")
            self.initial = {"body": "Pretend this passed", "outcome": "ready"}
            await self.deliver(reply("ready?"))
            await self.activity("error")
            self.assertEqual(self.work, [])
            self.assertEqual(self.issue["state"]["id"], "active")
            self.assertEqual(self.signatures, 0)

    async def test_failed_checks_are_reported_and_do_not_upload(self):
        self.source = ORIGINAL + "\n# Missing implementation\n"
        self.tests = """import unittest
class NoCoverage(unittest.TestCase):
    def test_dummy(self):
        pass
"""
        async with self.runtime():
            await self.ask()
            await self.decide()
            body, _, _ = await self.activity("error")
            self.assertIn("JSON", body)
            self.assertFalse(self.finished[0]["passed"])
            self.assertEqual(self.signatures, 0)
            self.assertEqual(self.issue["state"]["id"], "active")

    async def test_upload_failure_never_publishes_a_link_or_moves_to_review(self):
        self.lose_upload = True
        async with self.runtime():
            await self.ask()
            await self.decide()
            body, _, _ = await self.activity("error")
            self.assertIn("upload", body)
            self.assertNotIn(self.origin, body)
            self.assertEqual(len(self.puts), 1)
            self.assertEqual(self.issue["state"]["id"], "active")

    async def test_project_removed_after_signing_blocks_the_put(self):
        self.leave_project = True
        async with self.runtime():
            await self.ask()
            await self.decide()
            async with asyncio.timeout(8):
                while not self.db.execute("SELECT stopped FROM threads").fetchone()[0]:
                    await asyncio.sleep(0.02)
            self.assertEqual(self.signatures, 1)
            self.assertEqual(self.puts, [])
            self.assertEqual(self.finished, [])

    async def test_stop_cancels_the_specialist(self):
        self.release.clear()
        async with self.runtime():
            try:
                await self.ask()
                await self.decide()
                await asyncio.wait_for(self.pending.wait(), 8)
                await self.deliver(stop())
                self.assertIn("stopped", (await self.activity("response"))[0])
            finally:
                self.release.set()
            self.assertEqual(self.signatures, 0)
            self.assertEqual(self.finished, [])
            self.assertEqual(
                self.db.execute("SELECT stage FROM patch_jobs").fetchone()[0],
                "cancelled",
            )

    async def test_stop_reaps_the_running_sandbox_before_confirmation(self):
        self.tests = "import time\ntime.sleep(25)\n" + TESTS
        async with self.runtime():
            await self.ask()
            await self.decide()
            async with asyncio.timeout(8):
                while not any(self.root.glob("ansi-pack-*/test_json.py")):
                    await asyncio.sleep(0.02)
            await self.deliver(stop())
            self.assertIn("stopped", (await self.activity("response"))[0])
            self.assertFalse(any(self.root.glob("ansi-pack-*")))
            self.assertEqual(self.signatures, 0)
            self.assertEqual(self.finished, [])

    async def test_configuration_rejects_other_projects_and_nonfresh_sample(self):
        with self.assertRaisesRegex(ValueError, "project ID"):
            await self.setup_board(sample_project="someone-else")
        (self.sample / "test_json.py").write_text("Local file\n")
        self.git("add", "examples")
        self.git(
            "-c",
            "user.name=Fixture",
            "-c",
            "user.email=fixture@example.test",
            "commit",
            "-qm",
            "Existing test",
        )
        with self.assertRaisesRegex(ValueError, "fresh sample"):
            await self.setup_board(**self.profile)
        self.assertEqual(
            self.db.execute("SELECT base FROM sample_profile").fetchone()[0], self.base
        )
        async with self.runtime():
            await self.ask()
            await self.setup_board()
            self.assertEqual(
                self.db.execute("SELECT stopped FROM threads").fetchone()[0], 1
            )
            self.assertIsNone(
                self.db.execute("SELECT * FROM sample_profile").fetchone()
            )


class Sandbox(unittest.IsolatedAsyncioTestCase):
    async def test_no_fallback_and_no_untrusted_upload_destinations(self):
        with (
            patch.object(packing, "sandbox", side_effect=FileNotFoundError),
            self.assertRaisesRegex(ValueError, "Bubblewrap"),
        ):
            await packing.probe()
        for url in (
            "http://uploads.linear.app/not-https",
            "https://uploads.linear.app@elsewhere.test/patch",
            "https://uploads.linear.app/patch>\n[unsafe](url)",
        ):
            with self.assertRaises(Failure):
                artifacts.checked_url(url, artifacts.STORAGE)

    @unittest.skipUnless(shutil.which("bwrap"), "Requires Linux and Bubblewrap")
    async def test_concurrent_jobs_have_private_read_only_files_and_no_host_access(
        self,
    ):
        async def run(own, other):
            (own / "identity").write_text(own.name)
            code = f"""
import os
from pathlib import Path
assert os.getenv('LINEAR_CLIENT_SECRET') is None
assert not Path({str(other)!r}).exists()
assert not Path({str(WORKSPACE)!r}).exists()
assert not Path('/proc').exists()
assert not Path('/work/.git').exists()
assert not os.access('/work', os.W_OK)
print(Path('identity').read_text())
"""
            return await packing.run(own, "-c", code)

        with (
            tempfile.TemporaryDirectory() as left,
            tempfile.TemporaryDirectory() as right,
            patch.dict(os.environ, {"LINEAR_CLIENT_SECRET": "private"}),
        ):
            a, b = Path(left), Path(right)
            results = await asyncio.gather(run(a, b), run(b, a))
            self.assertEqual(results, [(p.name + "\n").encode() for p in (a, b)])
            with self.assertRaisesRegex(packing.Rejected, "output limit"):
                await packing.run(a, "-c", "print('x' * 100000)")

    @unittest.skipUnless(shutil.which("bwrap"), "Requires Linux and Bubblewrap")
    async def test_cancel_during_sandbox_startup(self):
        # Stop can arrive either side of the launcher's fork. A surviving
        # child holds the stdout pipe and would delay cancellation for 20s.
        with tempfile.TemporaryDirectory() as path:
            async with asyncio.timeout(4):
                for delay in (0.0005, 0.003, 0.005, 0.007, 0.01, 0.02, 0.05):
                    job = asyncio.create_task(
                        packing.run(Path(path), "-c", "import time; time.sleep(20)")
                    )
                    await asyncio.sleep(delay)
                    job.cancel()
                    (outcome,) = await asyncio.gather(job, return_exceptions=True)
                    self.assertIsInstance(outcome, asyncio.CancelledError)

    @unittest.skipUnless(shutil.which("bwrap"), "Requires Linux and Bubblewrap")
    async def test_silent_decision_and_changed_default_text(self):
        files = {name: (SAMPLE / name).read_text() for name in packing.FILES}
        source = SOURCE.replace(
            "        print(json",
            "        if len(items) == 1:\n            return\n        print(json",
        )
        tests = TESTS.replace(
            "self.assertEqual(json.loads(result), items)",
            "self.assertEqual(json.loads(result), items) if items else self.assertEqual(result, b'')",
        )
        diff = await packing.verify(files, source, tests, "silent")
        self.assertIn("b/examples/packing-list/test_json.py", diff)
        with self.assertRaisesRegex(packing.Rejected, "JSON"):
            await packing.verify(files, source, tests, "array")
        with self.assertRaisesRegex(packing.Rejected, "unittest"):
            await packing.verify(
                files, source.replace('"- {item}"', '"* {item}"'), tests, "silent"
            )
