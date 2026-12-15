import asyncio
import os
import time
from dataclasses import replace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from aiohttp import ClientSession
from evidence import measurements, milliseconds
from fixture import APPLICATION_ID, Example, event

from ansi_coworker import guided, managed
from ansi_coworker.bridge import (
    inbox,
    linear,
    listener,
    questions,
    server,
    state,
    webhooks,
)


class ReceiverTest(Example):
    async def test_only_signed_rejections_produce_a_private_setup_hint(self):
        private = "private actor and message"
        rejected = dict(event(), promptContext=private)
        rejected["agentSession"]["creatorId"] = private
        await self.deliver(rejected, tamper=True, expected=401)
        self.assertIsNone(managed.rejected_session(self.db))
        await self.deliver(rejected, expected=403)
        hint, receipt = guided.delivery(self.db, "marker", "question", since=0)
        self.assertIsNone(receipt)
        self.assertIn("HTTP 403", hint)
        self.assertIn("allowed", hint)
        self.assertNotIn(
            private,
            str(tuple(self.db.execute("SELECT * FROM rejected_session").fetchone())),
        )
        self.assertIsNone(managed.rejected_session(self.db, time.time() + 1))
        self.assertFalse(self.db.execute("SELECT 1 FROM inbox").fetchone())
        await self.deliver(event())
        self.assertIsNone(managed.rejected_session(self.db))

    async def test_signed_application_uuid_starts_without_github_and_survives_restart(
        self,
    ):
        self.assertIsNone(self.config.github)
        start = dict(event(), oauthClientId=APPLICATION_ID)
        await self.deliver(start)
        await self.activity("thought")
        await self.client.close()
        with patch.object(
            linear.Linear, "graphql", side_effect=AssertionError
        ) as lookup:
            await self.start_receiver()
            await self.deliver(start)
            await self.deliver(
                dict(event(prompt="answer"), oauthClientId=APPLICATION_ID)
            )
            lookup.assert_not_awaited()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM inbox").fetchone()[0], 2)
        stop = dict(event(prompt="stop"), oauthClientId=APPLICATION_ID)
        stop["agentActivity"]["signal"] = "stop"
        await self.deliver(stop)
        self.assertTrue(self.db.execute("SELECT stopped FROM threads").fetchone()[0])

    async def test_existing_grant_resolves_verified_application_on_receiver_start(self):
        await self.client.close()
        self.db.execute("DELETE FROM linear_application")
        await self.start_receiver()
        await self.deliver(dict(event(), oauthClientId=APPLICATION_ID))
        await self.activity("thought")
        await self.deliver(
            dict(
                event(), type="OAuthApp", action="revoked", oauthClientId=APPLICATION_ID
            )
        )
        await self.deliver(event("later"), expected=403)

    async def test_wrong_application_lookup_cannot_authorize_another_id(self):
        await self.client.close()
        self.db.execute("DELETE FROM linear_application")
        with patch.object(
            linear.Linear,
            "graphql",
            return_value={
                "applicationInfo": {"id": APPLICATION_ID, "clientId": "other"}
            },
        ):
            await self.start_receiver()
        await self.deliver(dict(event(), oauthClientId=APPLICATION_ID), expected=403)
        self.assertIn("OAuth app", managed.rejected_session(self.db))
        await self.deliver(event())
        await self.activity("thought")

    async def test_unavailable_application_lookup_retries_on_restart(self):
        await self.client.close()
        self.db.execute("DELETE FROM linear_application")
        with patch.object(linear.Linear, "graphql", side_effect=linear.Failure()):
            await self.start_receiver()
            await self.deliver(
                dict(event(), oauthClientId=APPLICATION_ID), expected=403
            )
        await self.deliver(event())
        await self.activity("thought")
        await self.client.close()
        await self.start_receiver()
        await self.deliver(dict(event("next"), oauthClientId=APPLICATION_ID))
        await self.activity("thought", "next")

    async def test_publish_recovery_reuses_one_reservation(self):
        await self.deliver(event())
        await self.activity("thought")
        first = inbox.claim(self.db)
        # Simulate the listener dying before it recorded the publish receipt.
        retry = inbox.claim(self.db)
        self.assertEqual(first["request"], retry["request"])
        self.assertEqual(
            self.db.execute("SELECT COUNT(*) FROM executions").fetchone()[0], 1
        )
        inbox.published(self.db, retry["request"], "input")
        self.assertIsNone(inbox.claim(self.db))

    async def test_board_check_is_reserved_once_and_cannot_revive_stopped_work(self):
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("INSERT INTO workflow VALUES(1,'in-progress','review',NULL)")
        self.db.execute(
            "INSERT OR IGNORE INTO delegations(thread,actor) VALUES('thread','human')"
        )
        row = inbox.claim(self.db)
        self.assertTrue(row["check_board"])
        self.assertEqual(
            tuple(
                self.db.execute("SELECT mode,board_check FROM work_items").fetchone()
            ),
            ("advice", "pending"),
        )
        self.assertIsNone(inbox.claim(self.db))
        self.assertEqual(
            self.db.execute(
                "SELECT COUNT(*) FROM outbox WHERE kind='board.start'"
            ).fetchone()[0],
            1,
        )
        with state.transaction(self.db):
            inbox.retire(self.db, row["thread"])
        inbox.checked(self.db, row["request"])
        self.assertIsNone(
            self.db.execute("SELECT 1 FROM inbox WHERE mode='delegate'").fetchone()
        )
        self.assertIsNone(inbox.claim(self.db))
        self.assertIsNone(self.db.execute("SELECT 1 FROM executions").fetchone())

    async def test_long_brief_stays_in_the_inbox_when_reply_context_is_full(self):
        original = "a" * 47000
        await self.deliver(dict(event(), promptContext=original))
        await self.activity("thought")
        self.db.execute(
            "UPDATE inbox SET mode='delegate', attempt='turn', event='input', finished=1"
        )
        later = event(prompt="later")
        later["agentActivity"]["content"]["body"] = "b" * 47000
        await self.deliver(later)
        row = self.db.execute("SELECT * FROM inbox WHERE activity='later'").fetchone()
        self.assertEqual(
            questions.prior_context(self.db, row),
            {"prior": [], "prior_incomplete": True},
        )
        self.assertEqual(
            self.db.execute("SELECT body FROM inbox WHERE event='input'").fetchone()[0],
            original,
        )

    async def test_restart_withdraws_only_the_removed_actors_work(self):
        await self.enable_projects()
        await self.deliver(event())
        await self.activity("thought")
        other = event("allowed")
        other["agentSession"]["creatorId"] = "other"
        await self.deliver(other)
        await self.activity("thought", "allowed")
        await self.deliver(event("allowed", prompt="removed"))
        await self.client.close()
        state.enqueue(self.db, "prompt:removed", "response", "do not send")
        original = self.config
        self.config = replace(original, actors={"other"}, project_creators={"other"})
        await self.start_receiver()
        self.assertEqual(self.db.execute(inbox.NEXT).fetchone()["thread"], "allowed")
        self.assertIsNone(self.db.execute("SELECT 1 FROM delivery_queue").fetchone())
        self.assertEqual(
            tuple(
                self.db.execute(
                    "SELECT mode,withdrawn FROM inbox WHERE request='prompt:removed'"
                ).fetchone()
            ),
            ("advice", 1),
        )
        await self.client.close()
        self.config = original
        await self.start_receiver()
        rows = self.db.execute("SELECT request,stopped FROM work_items")
        self.assertEqual(
            dict(rows),
            {
                "session:thread": 1,
                "session:allowed": 0,
                "prompt:removed": 1,
            },
        )
        self.assertIsNone(self.db.execute("SELECT 1 FROM delivery_queue").fetchone())

    async def test_uninstall_and_private_state(self):
        await self.client.close()
        await server.uninstall(self.db, self.config)
        row = self.db.execute("SELECT access,refresh FROM installation").fetchone()
        self.assertEqual(tuple(row), (None, None))
        with patch.dict(
            os.environ,
            ANSI_LINEAR_STATE_DIR=str(self.root / "live" / "secrets"),
            ANSI_LINEAR_WORKSPACE=str(self.root / "live"),
        ):
            with self.assertRaises(ValueError):
                state.directory()
            public = self.root / "public"
            public.mkdir()
            public.chmod(0o755)
            os.environ["ANSI_LINEAR_STATE_DIR"] = str(public)
            with self.assertRaises(ValueError):
                state.directory()
            os.environ["ANSI_LINEAR_STATE_DIR"] = str(self.root)
            self.assertEqual(state.directory(), self.root)

    async def test_admin_callback_single_use_expiry_and_team(self):
        for params in (self.install_params, {"state": "wrong", "code": "unused"}):
            result = await self.client.get("/oauth/callback", params=params)
            self.assertEqual(result.status, 400)
        url = linear.authorize(self.db, self.config)
        self.db.execute("UPDATE authorization SET expires=0")
        result = await self.client.get(
            "/oauth/callback",
            params={
                "state": parse_qs(urlsplit(url).query)["state"][0],
                "code": "unused",
            },
        )
        self.assertEqual(result.status, 400)
        self.assertEqual(len(self.tokens), 1)
        self.team = "other"
        await self.install(400)
        self.team = "team"
        self.org = "other"
        await self.install(400)
        row = self.db.execute("SELECT org,team,app FROM installation").fetchone()
        self.assertEqual(tuple(row), ("org", "team", "app"))

    async def test_refresh_rotation_and_reauthorization(self):
        self.db.execute("UPDATE installation SET expires=0")
        async with ClientSession() as http:
            api = linear.Linear(self.db, self.config, http)
            accesses = await asyncio.gather(*(api.access() for _ in range(5)))
        self.assertEqual(len(self.tokens), 2)
        self.assertEqual(accesses, [self.tokens[1][0]] * 5)
        self.assertEqual(
            tuple(
                self.db.execute("SELECT access,refresh FROM installation").fetchone()
            ),
            self.tokens[1],
        )
        await self.deliver(dict(event(), type="OAuthApp", action="revoked"))
        await self.deliver(event(), expected=403)
        self.assertEqual(
            tuple(
                self.db.execute("SELECT access,refresh FROM installation").fetchone()
            ),
            (None, None),
        )
        await self.install()
        await self.deliver(event())
        await self.activity("thought")

    async def test_tamper_time_identity_and_sender(self):
        await self.deliver(event(), tamper=True, expected=401)
        for offset in (-61000, 61000):
            await self.deliver(
                dict(event(), webhookTimestamp=int(time.time() * 1000) + offset),
                expected=401,
            )
        for field in ("organizationId", "oauthClientId", "appUserId"):
            await self.deliver(dict(event(), **{field: "other"}), expected=403)
        for field in ("creatorId", "organizationId", "appUserId", "issueId"):
            data = event()
            data["agentSession"][field] = "other"
            await self.deliver(data, expected=403)
        data = event()
        data["agentSession"]["issue"]["teamId"] = "other"
        await self.deliver(data, expected=403)
        data = event(prompt="other")
        data["agentActivity"]["userId"] = "other"
        await self.deliver(data, expected=403)
        await self.deliver(dict(event(), promptContext="a" * 49000), expected=413)
        await self.deliver(dict(event(), promptContext="a" * 525000), expected=413)
        self.assertFalse(self.db.execute("SELECT 1 FROM inbox").fetchone())
        self.assertFalse(self.calls)

    async def test_replay_and_receipt_with_runtime_down(self):
        data = event()
        start = time.monotonic()
        await self.deliver(data, "first")
        response = time.monotonic() - start
        _, _, sent = await self.activity("thought")
        print(
            f"\nLocal receiver HTTP 200 in {response:.3f}s, first thought in {sent - start:.3f}s (ansi stopped)"
        )
        measurements["runtime_stopped_ms"] = {
            "webhook_ack": milliseconds(response),
            "first_thought": milliseconds(sent - start),
        }
        self.assertLess(response, 5)
        self.assertLess(sent - start, 10)
        await self.deliver(data, "first")
        await self.deliver(data, "retry")
        await self.deliver(event(prompt="answer"))
        await self.deliver(event(prompt="answer"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM inbox").fetchone()[0], 2)
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM outbox").fetchone()[0], 1
        )
        self.assertEqual(len(self.calls), 1)

    async def test_no_success_when_store_fails(self):
        self.db.execute("""CREATE TRIGGER broken BEFORE INSERT ON outbox
          BEGIN SELECT RAISE(ABORT,'storage failure'); END""")
        await self.deliver(event(), "failed", expected=503)
        for table in ("inbox", "threads", "outbox", "deliveries"):
            self.assertFalse(self.db.execute("SELECT 1 FROM " + table).fetchone())
        self.db.execute("DROP TRIGGER broken")
        await self.deliver(event(), "failed")
        await self.activity("thought")

    async def test_receiver_restart_after_commit_and_retry(self):
        await self.client.close()
        webhooks.accept(self.db, self.config, "delivery", event())
        self.assertFalse(self.calls)
        self.fail_once = True
        await self.start_receiver()
        _, remote, _ = await self.activity("thought")
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(*self.calls)
        await asyncio.sleep(0.03)
        self.assertEqual(
            self.db.execute("SELECT remote FROM outbox").fetchone()[0], remote
        )

    async def test_stop_closure_revocation_and_echoes(self):
        await self.deliver(dict(event(), type="Comment", action="create"))
        await self.deliver(dict(event(), type="Notification"))
        data = event(prompt="echo")
        data["agentActivity"]["userId"] = "app"
        await self.deliver(data)
        data["agentActivity"]["content"]["type"] = "response"
        await self.deliver(data)
        self.assertFalse(self.db.execute("SELECT 1 FROM inbox").fetchone())
        await self.deliver(event())
        await self.activity("thought")
        data = event(prompt="halt")
        data["agentActivity"]["signal"] = "stop"
        await self.deliver(data)
        await self.deliver(event(prompt="late"))
        self.assertFalse(self.db.execute(inbox.NEXT).fetchone())
        self.assertIn("stopped", (await self.activity("response"))[0])
        self.assertEqual(
            self.db.execute("SELECT count(*) FROM inbox WHERE mode!='stop'").fetchone()[
                0
            ],
            1,
        )
        await self.deliver(event("second"))
        await self.activity("thought", "second")
        await self.deliver(
            dict(
                event(),
                type="Issue",
                action="update",
                data={"id": "issue", "completedAt": "today", "teamId": "team"},
            )
        )
        self.assertFalse(self.db.execute(inbox.NEXT).fetchone())
        await self.deliver(
            dict(
                event(),
                type="PermissionChange",
                action="teamAccessChanged",
                removedTeamIds=["team"],
            )
        )
        await self.deliver(event("new"), expected=403)

    async def test_causal_mapping_rejects_spoofed_or_private_output(self):
        await self.deliver(event())
        await self.activity("thought")
        self.db.execute("UPDATE inbox SET event='evt'")
        # A match with no committed question cannot authorize a reply.
        self.assertFalse(
            listener.collect(
                self.db,
                {
                    "type": "runtime.wait.matched",
                    "source": "ansi",
                    "session_id": "agent/liaison/linear-org-issue",
                    "caused_by": "evt",
                    "id": "resumed",
                    "cursor": 1,
                    "payload": {"event_type": "linear.reply", "handle": "unknown"},
                },
            )
        )
        self.assertIsNone(self.db.execute("SELECT matched FROM inbox").fetchone()[0])
        attempt = {
            "type": "runtime.attempt.completed",
            "source": "ansi",
            "session_id": "agent/liaison/linear-org-issue",
            "caused_by": "evt",
            "id": "turn",
            "cursor": 2,
        }
        self.assertFalse(listener.collect(self.db, attempt))
        update = dict(
            attempt,
            type="liaison.update",
            source="agent:liaison",
            caused_by="turn",
            payload={"body": "public"},
        )
        for i, changes in enumerate(
            [
                {"caused_by": "wrong"},
                {"source": "agent:other"},
                {"session_id": "agent/liaison/linear-other-issue"},
                {"payload": {"body": "answer", "thread": "other"}},
                {"payload": {"body": " "}},
            ],
            3,
        ):
            self.assertFalse(
                listener.collect(self.db, dict(update, cursor=i, **changes))
            )
        self.assertTrue(listener.collect(self.db, dict(update, cursor=8)))
        self.assertFalse(listener.collect(self.db, dict(update, cursor=8)))
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) FROM outbox WHERE kind='response'"
            ).fetchone()[0],
            1,
        )
