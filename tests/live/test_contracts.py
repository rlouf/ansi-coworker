"""Review the wire contract independently of the model and project policy."""

import json
import unittest
from pathlib import Path

from jsonschema import Draft202012Validator

from ansi_coworker import contracts
from ansi_coworker.bridge.listener import UPDATE_VALIDATOR

ROOT = Path(__file__).resolve().parents[2]


class Contracts(unittest.TestCase):
    def test_published_events_match_the_host(self):
        for name, schema in contracts.events().items():
            Draft202012Validator.check_schema(schema)
            disk = json.loads((ROOT / "live/events" / (name + ".json")).read_text())
            self.assertEqual({"$schema": contracts.DIALECT, **schema}, disk)
        agent = (ROOT / "live/agents/liaison.md").read_text()
        header = agent.split("\n---\n", 1)[0].split("  schema: ", 1)[1]
        self.assertEqual(json.loads(header), UPDATE_VALIDATOR.schema)

    def test_project_decisions_are_exclusive_and_never_supply_routing(self):
        draft = {
            "body": "Draft",
            "project": {"name": "Example", "summary": "An example"},
        }
        self.assertTrue(UPDATE_VALIDATOR.is_valid(draft))
        for payload in [
            dict(draft, outcome="ready"),
            dict(draft, project=dict(draft["project"], team="other")),
            {"body": "  "},
            {"body": "Hello", "thread": "other"},
            {"body": "Hello", "outcome": "implement"},
            {"body": "Hello", "work_log": {"plan": "missing evidence"}},
        ]:
            with self.subTest(payload=payload):
                self.assertFalse(UPDATE_VALIDATOR.is_valid(payload))
