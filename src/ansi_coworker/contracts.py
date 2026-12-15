"""Canonical wire shapes. Host authorization and private state stay outside these."""

from .worklog import FIELDS, LINE_LIMIT, SUBISSUE_LIMIT, TITLE_LIMIT

DIALECT = "https://json-schema.org/draft/2020-12/schema"


def text(limit=None):
    value = {"type": "string", "minLength": 1}
    if limit:
        value["maxLength"] = limit
    return value


def record(required, **optional):
    return {
        "type": "object",
        "properties": required | optional,
        "required": list(required),
        "additionalProperties": False,
    }


WORK_LOG = record(
    {key: text(LINE_LIMIT) for key in FIELDS},
    subissues={"type": "array", "maxItems": SUBISSUE_LIMIT, "items": text(TITLE_LIMIT)},
)
PROJECT = record({"name": text(100), "summary": text(240)})
BODY_LIMIT = 8000
UPDATE = record(
    {"body": text(BODY_LIMIT) | {"pattern": r"\S"}},
    outcome={"type": "string", "enum": ["ready", "question", "resumed"]},
    work_log=WORK_LOG,
    project=PROJECT,
)
# Project suggestions can only enter the explicit human approval flow.
UPDATE["dependentSchemas"] = {
    "project": {
        "not": {"anyOf": [{"required": ["outcome"]}, {"required": ["work_log"]}]}
    }
}


def request(*, reply=False):
    required = {
        key: text()
        for key in (
            "organization_id",
            "team_id",
            "issue_id",
            "agent_session_id",
            "actor_id",
            "request_id",
            "body",
        )
    }
    optional = {}
    if reply:
        required["activity_id"] = text()
        optional.update(
            prior={
                "type": "array",
                "items": record(
                    {"from": {"enum": ["human", "ansi"]}, "body": {"type": "string"}}
                ),
            },
            previous_work_log=WORK_LOG,
            prior_incomplete={"type": "boolean"},
        )
    required["mode"] = {"enum": ["advice", "delegate"]}
    return record(
        required,
        **optional,
        pr_target=text(),
        github_repo=text(),
        can_propose_project={"type": "boolean"},
    )


def events():
    return {
        "linear.request": request(),
        "linear.reply": request(reply=True),
        "liaison.update": UPDATE,
    }
