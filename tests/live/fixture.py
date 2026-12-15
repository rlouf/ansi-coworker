"""Signed synthetic Linear requests. All HTTP traffic stays on loopback."""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from ansi_coworker.bridge import linear, server, state

QUESTION = "What does packlist print with no arguments?"
APPLICATION_ID = "c745bfd9-c974-4f90-b61c-c8c16c96ebe3"
FOLLOWUP = "Does that include a newline?"
PROJECT_REQUEST = "Create a Linear project for a JSON export."
PROJECT = {"name": "Packing list export", "summary": "Add an opt-in JSON format."}
OVERVIEW = "## Goal\nKeep text output unchanged.\n\n## Success criteria\nTest empty lists and Unicode."


def reply(body, activity="decision", thread="thread", actor="human"):
    data = event(thread, prompt=activity)
    data["agentActivity"]["userId"] = actor
    data["agentActivity"]["content"]["body"] = body
    return data


def event(thread="thread", issue="issue", prompt=None):
    session = {
        "id": thread,
        "issueId": issue,
        "organizationId": "org",
        "appUserId": "app",
        "creatorId": "human",
        "issue": {"id": issue, "teamId": "team", "title": "Packing list"},
    }
    payload = {
        "webhookTimestamp": int(time.time() * 1000),
        "type": "AgentSessionEvent",
        "action": "created",
        "agentSession": session,
        "organizationId": "org",
        "oauthClientId": "client",
        "appUserId": "app",
        "promptContext": QUESTION,
    }
    if prompt:
        del payload["promptContext"]
        payload.update(
            action="prompted",
            agentActivity={
                "id": prompt,
                "agentSessionId": thread,
                "userId": "human",
                "content": {"type": "prompt", "body": FOLLOWUP},
            },
        )
    return payload


class Example(unittest.IsolatedAsyncioTestCase):
    activity_timeout = 8

    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = state.connect(self.root)
        self.addCleanup(self.db.close)
        self.config = linear.Config(
            "client",
            secrets.token_hex(),
            secrets.token_hex(),
            "https://example.test/oauth/callback",
            "team",
            frozenset(["human"]),
        )
        self.tokens = []
        self.received = asyncio.Queue()
        self.calls = []
        self.activities = {}
        self.activity_reads = []
        self.fail_once = False
        self.project_inputs = []
        self.projects = {}
        self.lookups = []
        self.lose_create_response = False
        self.on_create = None
        self.deny_create = False
        self.team = "team"
        self.org = "org"
        api = web.Application()
        api.router.add_post("/oauth/token", self.token)
        api.router.add_post("/oauth/revoke", self.revoke)
        api.router.add_post("/graphql", self.graphql)
        self.api = TestServer(api)
        await self.api.start_server()
        self.addAsyncCleanup(self.api.close)
        self.enterContext(
            patch.object(linear, "API", str(self.api.make_url("")).rstrip("/"))
        )
        await self.start_receiver()
        self.install_params = await self.install()

    async def enable_projects(self):
        await self.client.close()
        self.config = replace(
            self.config,
            actors=frozenset({"human", "other", "reader"}),
            project_creators=frozenset({"human", "other"}),
        )
        await self.start_receiver()

    async def start_receiver(self):
        app = server.application(self.root, self.db, self.config)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    async def token(self, request):
        form = await request.post()
        self.assertEqual(form["client_id"], "client")
        self.assertEqual(form["client_secret"], self.config.secret)
        if form["grant_type"] == "refresh_token":
            self.assertEqual(form["refresh_token"], self.tokens[-1][1])
        else:
            self.assertEqual(form["redirect_uri"], self.config.redirect)
            digest = hashlib.sha256(form["code_verifier"].encode()).digest()
            self.assertEqual(
                base64.urlsafe_b64encode(digest).decode().rstrip("="), self.challenge
            )
        access, refresh = secrets.token_hex(), secrets.token_hex()
        self.tokens.append((access, refresh))
        return web.json_response(
            {"access_token": access, "refresh_token": refresh, "expires_in": 86400}
        )

    async def revoke(self, request):
        body = await request.post()
        self.assertEqual(body["token"], self.tokens[-1][1])
        self.assertEqual(body["token_type_hint"], "refresh_token")
        return web.Response()

    async def graphql(self, request):
        self.assertEqual(
            request.headers["Authorization"], "Bearer " + self.tokens[-1][0]
        )
        data = await request.json()
        if data["query"] == linear.APPLICATION:
            self.assertEqual(data["variables"], {"client": "client"})
            return web.json_response(
                {
                    "data": {
                        "applicationInfo": {"id": APPLICATION_ID, "clientId": "client"}
                    }
                }
            )
        if data["query"].startswith("query Installation"):
            self.assertEqual(data["variables"], {"team": "team"})
            return web.json_response(
                {
                    "data": {
                        "viewer": {"id": "app", "organization": {"id": self.org}},
                        "team": {"id": self.team},
                    }
                }
            )
        if data["query"].startswith("mutation CreateProject"):
            self.assertIn("projectCreate(input: $input)", data["query"])
            values = data["variables"]["input"]
            self.project_inputs.append(values)
            if self.deny_create:
                raise web.HTTPForbidden()
            project = {
                "id": values["id"],
                "url": "https://linear.app/example/project/exports-abcdef123456",
            }
            self.projects[values["id"]] = project
            if self.on_create:
                await self.on_create()
            if self.lose_create_response:
                raise web.HTTPServiceUnavailable()
            return web.json_response(
                {"data": {"projectCreate": {"project": project, "success": True}}}
            )
        if data["query"].startswith("query ProjectById"):
            key = data["variables"]["id"]
            self.lookups.append(key)
            return web.json_response({"data": {"project": self.projects.get(key)}})
        if data["query"] == linear.LOOKUP:
            key = data["variables"]["id"]
            self.activity_reads.append(key)
            if key not in self.activities:
                return web.json_response(
                    {"errors": [{"extensions": {"code": "ENTITY_NOT_FOUND"}}]}
                )
            return web.json_response({"data": {"agentActivity": self.activities[key]}})
        self.assertIn("agentActivityCreate(", data["query"])
        self.assertNotIn("commentCreate", data["query"])
        post = data["variables"]["input"]
        self.calls.append(post)
        if self.fail_once:
            self.fail_once = False
            raise web.HTTPTooManyRequests()
        activity = post["id"]
        self.activities[activity] = {
            "id": activity,
            "agentSession": {"id": post["agentSessionId"]},
            "user": {"id": "app"},
            "archivedAt": None,
            "content": post["content"],
            "signal": post.get("signal"),
            "signalMetadata": post.get("signalMetadata"),
        }
        self.received.put_nowait((post, activity, time.monotonic()))
        return web.json_response(
            {
                "data": {
                    "agentActivityCreate": {
                        "success": True,
                        "agentActivity": {"id": activity},
                    }
                }
            }
        )

    async def install(self, status=200):
        url = urlsplit(linear.authorize(self.db, self.config))
        params = parse_qs(url.query)
        self.assertEqual(params["actor"], ["app"])
        self.assertEqual(params["scope"], ["read,write,app:assignable,app:mentionable"])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.challenge = params["code_challenge"][0]
        self.assertNotIn(self.config.secret, url.query)
        query = {"state": params["state"][0], "code": secrets.token_hex()}
        result = await self.client.get("/oauth/callback", params=query)
        self.assertEqual(result.status, status)
        return query

    async def deliver(self, payload, delivery=None, expected=200, tamper=False):
        raw = json.dumps(payload).encode()
        digest = hmac.digest(self.config.signing.encode(), raw, "sha256").hex()
        result = await self.client.post(
            "/webhooks/linear",
            data=raw + b" " if tamper else raw,
            headers={
                "Linear-Signature": digest,
                "Linear-Delivery": delivery or str(uuid4()),
            },
        )
        self.assertEqual(result.status, expected)

    async def activity(self, kind, thread="thread"):
        post, activity, when = await asyncio.wait_for(
            self.received.get(), self.activity_timeout
        )
        self.assertEqual(post["content"]["type"], kind)
        self.assertEqual(post["agentSessionId"], thread)
        # A visible activity can still be in flight. Normal callers need the
        # durable receipt. Crash tests take directly from received instead.
        async with asyncio.timeout(3):
            while not self.db.execute(
                "SELECT 1 FROM outbox WHERE remote=?", (activity,)
            ).fetchone():
                await asyncio.sleep(0.01)
        return post["content"]["body"], activity, when
