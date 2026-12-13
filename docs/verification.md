# Verifying a reply

## Recorded local run

`make test-live` ran on Linux with Python 3.12 and the
[pinned ansi build](runtime.md#build-ansi-with-mcp-call-hooks). All 46
tests passed. The HTTP endpoints for Linear and the model ran on loopback.
The [payload builder](../tests/live/fixture.py) uses synthetic IDs and
shortened event bodies based on the [webhook schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql).
No event in this test came from a customer workspace.

With the runtime **stopped**, elapsed time from sending a signed create
to HTTP 200 was **3 ms**. The first `thought` reached the stand-in for
Linear in **4 ms** from the same start, rounded to milliseconds. The
[receiver tests](../tests/live/test_receiver.py) enforce the five-second
HTTP and ten-second activity limits. Timing includes local persistence and
loopback HTTP. It excludes public network and Linear API latency.

The [runtime test](../tests/live/test_runtime.py) started
[`liaison-listener`](../plugins/liaison-listener/plugin.yaml) after the first receipt.
It restarted ansi after the first answer
and simulated losing the local record of a successful publish. The replay
recovered the same event ID without another model turn.

| Thread | Input cursor | Completed attempt | Committed update | GraphQL activity |
| --- | --- | --- | --- | --- |
| First | `linear.request` 1 | 6 | 7 | One response about empty output |
| First, after restart | `linear.reply` 10 | 15 | 16 | One response about the missing newline |
| Second, same issue | `linear.request` 19 | 24 | 25 | One response to the second thread |
| Third, other issue | `linear.request` 28 | 33 | 34 | One response to the third thread |

The recorded values are journal cursors from one run. The listener follows
`caused_by` IDs and checks the session and source. It never assumes cursor
spacing. SQLite records the operation UUID and the activity ID returned by
the API. A response body cannot select a destination. The local model
returns fixed text. Run `make test` to check the actual CLI behavior.

Other checks cover OAuth state replay and expiry, credential rotation and
uninstall, tampered and stale events, wrong identity, duplicate deliveries,
a failed storage transaction, a failed post, restart before dispatch, an
early follow-up, a matched wait, an active stop with another thread queued,
and the same issue ID in a second organization.

## MCP reads

The [Linear read tests](../tests/live/test_linear_reads.py) install
[linear-reads](../plugins/linear-reads/plugin.yaml) from the checkout.
They verify the hosted endpoint, OAuth read scope and eight read grants,
then substitute a loopback endpoint and a disposable OAuth account. The
runtime discovers authorization metadata and sends the reader's bearer
token there. Browser authorization and the live service remain untested.

The tests call all eight tools through the mounted 9P actions. They check
that writes and a separate `linear` plugin stay out of the liaison's tool
list, that incorrect issue and team IDs block dispatch, and that provider
errors and stopped requests withhold results. Both read plugins also pass
`ansi plugins doctor` in this profile.

The [GitHub tests](../tests/live/test_github.py) hold a scripted turn open
and call [`github-reads`](../plugins/github-reads/plugin.yaml) over ansi's 9P interface.
A stdio fixture records
which calls reached the server. Missing credentials, an inactive caller,
an unexpected repository or unsafe arguments block dispatch. The second
hook withholds binary or oversized content, provider errors and results
from a stopped or superseded request. An allowed file arrives as an
embedded text resource alongside the status message.

Run `make test-github` with [GitHub MCP Server v2.3.0](https://github.com/github/github-mcp-server/releases/tag/v2.3.0)
on the host PATH for a separate [contract test](../tests/live/official_github.py).
It runs the official binary through the same mounted actions and both host
hooks, with a loopback GitHub Enterprise API fixture and a throwaway token.
The check covered file text at a commit, commit details,
an issue, open PRs, a PR and its changed files. It uses no private repository.

## GitHub PR wakeups

The [feedback tests](../tests/live/test_github_feedback.py) sign synthetic
GitHub deliveries and send them through the receiver. A local `GET /user`
endpoint verifies that the personal token is used once at startup. Only
the connected numeric user ID qualifies for all three event types.
A signed Linear follow-up watches a PR. A conversation comment wakes the
running liaison.
An inline comment and an approval with an empty body arrive while ansi is
down. On restart they produce one turn each in the original Linear thread,
including the correct source links. Redelivering the approval adds no turn.

Other tests exercise invalid signatures, ordinary issues, bots, unknown
reviewers, a second thread trying to claim a watch, configuration changes,
issue closure and an unwatch during a running turn. A subsequent Linear
follow-up still receives a reply.

## Linear project creation

The installed listener accepted a structured project draft from the scripted
model. The host displayed an elicitation with **Create project** and
**Cancel**. A signed selection triggered a single `projectCreate` at the
local GraphQL endpoint. The team came from the installation and the lead
from the requester. The reply used the URL returned by that endpoint.

[Project tests](../tests/live/test_projects.py) cover disabled access,
invalid fields, actor and thread mismatches, cancellation, stale choices,
Stop, access removal, replay and provider errors. When the test server
saved a project and lost the response, the writer found it by UUID and
delivered the original link. These tests never create a live project.

## Live verification still needed

Run the [test-team walkthrough](linear.md#ask-and-follow-up) with an
admin-installed app, public HTTPS endpoint, configured model and working
VM. Keep the receiver up and pause ansi for the first mention. Measure
HTTP 200 in the webhook delivery view or a path-only proxy timing log.
This query reports the interval from local acceptance to a successful
activity response without printing credentials, IDs or message bodies.

```sh
sqlite3 -readonly "$ANSI_LINEAR_STATE_DIR/bridge.sqlite" '
SELECT i.rowid AS request_number, o.kind, o.tries AS retries,
       round(1000 * (o.sent - i.received)) AS elapsed_ms,
       o.remote IS NOT NULL AS delivered
FROM inbox i JOIN outbox o USING(request)
ORDER BY i.rowid, o.rowid;'
```

Record whether the first receipt met both limits, whether the response
appeared exactly once in the right thread, whether a follow-up used that
thread, whether the human assignee stayed put on delegation and whether
issue fields and sample files stayed unchanged for a question.

For live MCP checks, verify the scope of the dedicated [Linear account](linear.md#connect-linear-reads)
and follow the [GitHub walkthrough](linear.md#connect-github). Confirm the
assistant can cite file contents and decline access to a second repository.

For [PR wakeups](linear.md#watch-a-pull-request), watch a disposable PR
from a test thread. Use the connected GitHub account to post a conversation comment,
an inline comment and a review. Check the source links, thread and delivery
statuses. Redeliver one event and verify the reply count stays the same.
Check that another user's comment and the connected user's comment on an
unlinked PR start no turns. Unwatch the PR and repeat the check.

For an installation that enables project creation, also run the
[project walkthrough](linear.md#create-a-linear-project) in a disposable
team. Check the actual selection payload, the app's project permissions,
the returned URL, team and lead. Test Cancel before approving a draft.

For a sanitized comparison, observe an independent mention and a delegation
on the same disposable issue, then a prompted reply and a stop. In a private
copy of the fixture, retain only the action, the presence of comment and
source-comment fields, session type, activity type, signal and consistent
placeholders for the relationships between IDs. Replace every text body.
Discard headers, signing material, URLs, guidance and the original JSON.
Treat origin as ambiguous until a reliable distinction is demonstrated.
Neither trigger alone authorizes a write. Project creation requires a separate decision.
