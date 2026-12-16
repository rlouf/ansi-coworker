# Verifying a reply

The [release report](release.md) ties the recorded checks to their
tested revisions and lists the remaining live checks.

## Run the regression suite

Start from a Linux checkout with Git, Make, Python 3.11+ and
[uv](https://docs.astral.sh/uv/). Run `make test-setup` once with network
access to install the locked SDK and receiver dependencies. Then run the
default suite as often as needed, including on a disconnected machine.

```sh
make test-offline
```

The [scripted worker](../tests/live/scripted.py) drives the production
listener over temporary SQLite state and Unix sockets. Signed webhooks
go through the HTTP receiver. The tests control publication, journal
acknowledgements, retry time and failure points. The clock moves forward
only after the writer reports its next wakeup. OAuth, GraphQL and file
storage use local fixtures. The tests need neither ansi binaries nor an app.
The runner clears inherited credentials, uses a temporary home and rejects
non-loopback Python socket connections.

| Command | What it exercises | Additional requirements |
| --- | --- | --- |
| `make walkthrough` | One mention and one delegated patch across a restart. Local Linear and model fixtures, real listener, journal, sandbox tests and Git checks. | [Pinned CLI, Linux and Bubblewrap](quickstart.md#install-the-local-tools) |
| `make check-docs` | Check local links and headings, Bash syntax and sample configurations in a clean profile. | Git, Bash and ansi v0.11.0 |
| `make test-offline` | Signed delivery, routing, authorization, conflicts, recovery, sample review and the original CLI tests. The sandbox verdict is scripted. Git checks and applies the actual diff in a disposable checkout. | None after setup |
| `make test-runtime` | Installed listener, SDK, MCP read policies, real journal, native waits, restart, resume, cancellations and terminal failures. The model stages waits through the mounted action over 9P. Guest commands are disabled. | [ansi v0.11.0](https://github.com/rlouf/ansi/releases/tag/v0.11.0) |
| `make test-vm` | The same delegation and restart scenario with the scripted model calling Bash in a real guest. It must run `linear-turn --wait` and read the matched decision using `linear-turn` after restart. | The release, Linux, QEMU and usable KVM |
| `make test-drafts` | Draft PRs, signed CI checks, revisions and recovery. Real sandbox tests and local Git clones behind a simulated GitHub API. | The release, Bubblewrap, util-linux and system Python |
| `make test-live` | Full integration suite including both MCP read plugins. Reports skips when sandbox tools are missing. | [Release with MCP hooks](runtime.md#verify-mcp-call-hooks) |

Keep the release's `ansi`, `ansi-runtime` and `ansi-shell-guest` together
on `PATH`. For [guest setup](https://github.com/rlouf/ansi/blob/v0.11.0/crates/shell/LINUX.md),
run as a regular user with access to `/dev/kvm`. Install `qemu-system-x86`
on x86-64 or `qemu-system-arm` and `ipxe-qemu` on ARM64. The temporary profile downloads
the [matching boot bundle](runtime.md#linux-guest-boot) and OCI image.
It uses the release kernel and initramfs unchanged. An explicit VM run fails if the host lacks KVM.
All these profiles use synthetic provider data and scripted model replies.
Only the [manual smoke check](#live-verification-still-needed) contacts Linear.

### Reading the evidence

The Apple Silicon job checks the macOS downloads, runs the setup, MCP
policy and process lifecycle tests and restarts the real listener with a local model
fixture. It runs the vfkit guest test only when the runner exposes hardware
virtualization. Check the job log for a skipped guest boot.

The [walkthrough](../tests/live/walkthrough.py) prints a synthetic conversation
and the file summary from `git apply --stat`. It checks the wait again after
restart and verifies the digest and applicability of the private download.
The [release job](../.github/workflows/regression.yml) also runs the
documentation checks, lints the example GitHub workflow and scans the
tracked release tree and generated test evidence with Gitleaks. Review
any screenshots and logs manually before sharing. Never publish a private
issue, OAuth link, signed download URL or raw installation database.

Successful profiles write JSON to `.state/test-results/`. The
[regression workflow](../.github/workflows/regression.yml) runs the offline
and checksum-pinned release suites on pull requests and main. It runs the
guest test when the hosted runner has working KVM and QEMU, and records
a notice otherwise. ARM64 runners also initialize the image builder's
network device on a paused QEMU machine to check its firmware without KVM.
Enable **drafts** in a manual workflow run for the
optional publishing profile. No app, model or publishing secrets are provided.
Only the named JSON reports are archived for 14 days. Raw journals,
databases, model inputs, webhook bodies and signed URLs stay out of the reports.

The [setup tests](../tests/live/test_setup.py) interrupt the wizard after
each prompt and installation step, compare interactive and unattended
results and check private file modes, redaction and recovery. The
[guest test](../tests/live/vm.py) runs the unattended installer twice
and uses its workspace, listener and boot files for a real VM restart.
The [terminal test](../tests/live/first_run.py) runs `./ansi-coworker setup`
in a fresh copy under a pseudo-terminal on that KVM runner. It uses
Caddy with a disposable CA and redirects only the test copy's provider
URLs to loopback. It exercises OAuth, replays both signed deliveries,
checks the original thread's two responses and runs start, status and
stop. The [route tests](../tests/live/test_guided.py) simulate a Cloudflare
Quick Tunnel and the Tailscale CLI. They cover sign-in, permission to
publish, conflicts with existing Serve routes, restart and removal. They
exercise the receiver on each private socket. No public tunnel opens in CI.

The guest job checks the [HTTPS allowlist](../deploy/Caddyfile) with a
disposable local CA. On a GitHub-hosted runner with KVM it also installs
the [systemd services](deployment.md) under a dedicated account. The
[installation drill](../tests/live/host_services.py) checks secret access,
the private 9P socket, missing model and listener diagnostics, a real VM
wait, a cold backup, an acknowledgement while ansi is down and a
duplicate reply after recovery.
The [restore test](../tests/live/test_clarification.py) runs the continuation
from an isolated copy using local fixtures. The [operator checklist](deployment.md#test-loss-of-service)
covers a machine reboot and a public HTTPS endpoint.

The [offline trace](evidence/offline.json) covers two simulated one-hour
idle intervals. The [runtime trace](evidence/runtime.json) records real
elapsed time on loopback and the allowlisted journal events across restart.
Each trace must show zero receiver HTTP calls at idle, including zero issue
or comment queries. The only permitted sequence after the webhook is a
token refresh, a rate-limited thought, the same thought retried and one
answer. The [draft report](evidence/drafts.json) records sandbox profile
timing. These profiles overlap, so their counts should be read separately.

The [clean checkout](release.md#observed-results) passed 92 offline tests
and 45 runtime tests. As an earlier negative control in a disposable copy, changing the
inbox insert in `webhooks.record` from `INSERT OR IGNORE` to `INSERT` made
the suite fail. The [reordered prompt test](../tests/live/test_offline.py)
received HTTP 503 on the second delivery of the same logical prompt.
The earlier optional draft profile passed 11 tests.
The local host lacked KVM. On a GitHub-hosted Linux runner, the
[guest check](evidence/vm.json) launched the mounted skill on both sides
of the restart. The guest staged the native wait and read the matching
decision. A real Linear app and a live model still require the manual check.

## Recorded local run

All 152 tests in `make test-live` passed in groups on Linux with
Python 3.12 and the [ansi build used for that run](https://github.com/rlouf/ansi/tree/487cfbd4ca74082a6027f1b5146d9a99099ce718).
The HTTP endpoints for Linear and the model ran on loopback.
The [payload builder](../tests/live/fixture.py) uses synthetic IDs and
shortened event bodies based on the [webhook schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql).
No event in this test came from a customer workspace.

With the runtime **stopped**, elapsed time from sending a signed create
to HTTP 200 was **7 ms**. The first `thought` reached the stand-in for
Linear in **8 ms** from the same start, rounded to milliseconds. The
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

## Terminal failures and quiet turns

The 13 [failure tests](../tests/live/test_failures.py) also passed on
stock ansi v0.10.0. They exercise the
[operator report](linear.md#check-a-quiet-thread) against a real runtime
and controlled outages on loopback. Run them separately from the checkout
after `make prepare-live` with the host PATH set as in the setup guide.

```sh
uv run --locked --extra live --extra runtime python -m unittest discover -s tests/live -p test_failures.py -v
```

| Fault or control | Observed outcome |
| --- | --- |
| Model endpoint returned HTTP 503 through three queue attempts | Two scheduled retries stayed quiet. One dead letter queued one host-authored error for the original thread. |
| Linear token endpoint returned HTTP 503 while that error was pending | Health exited with code 1 and reported the original operation. Restarting the receiver delivered the saved error without the model. A webhook redelivery and runtime restart produced no extra activity. |
| Model recovered for the second attempt | The thread received one answer and no error. |
| Temporary agent completed with its output declaration removed | The listener recovered the five-second deadline after a restart. The thread received one error even with the model unavailable. |
| A deadline expired before a committed update replayed | The listener caught up with the journal and delivered only the saved reply. |
| A native wait, worker handoff, pending answer, Stop or revoked access | No false report. A failed specialist generated a host error without another liaison turn. |

The tests inject diagnostic text into model, HTTP and journal failures
and check that neither the activity nor the operator report exposes it.
Another test resolves an uncertain error by its exact activity UUID and
verifies that recovery starts no work. The GitHub tests trace repeated
deliveries to one request and a CI check through the worker and final
handoff.

## Interrupted delivery

The [delivery tests](../tests/live/test_delivery.py) use SQLite triggers,
interrupted HTTP responses, and a journal fixture that disconnects on
either side of a consumer checkpoint. A separate test exits the receiver
process abruptly inside the SQLite receipt transaction, immediately
after deleting the send marker. It restarts both services with the same
store and journal and uses the installed listener and actual ansi runtime.

| Interruption | Observed on recovery |
| --- | --- |
| Listener exits after committing a response and before waking the sender | Restarting the listener delivers the queued reply once. The receiver stays up and the model runs once. |
| Drop both local notifications | The local queue checks recover the original request and answer without a new webhook. |
| Start against an empty replacement journal | The listener reports a mismatch and leaves the input queued. Returning to the original journal delivers one response. |
| Lose the pairing receipt or substitute an event at the same cursor | Reconnection reuses the saved installation ID. A conflicting event prevents replay. |
| Roll back the local journal transaction | Neither the queued result nor the new cursor survives. Replay creates one operation. |
| Lose the checkpoint request or its receipt | The recorded starting cursors were `0, 0, 0, 1` across the rollback and two disconnects. Both checkpoint attempts saw the same committed operation ID from a second SQLite connection. |
| Lose the response after a label add | Reading the issue restores ownership. A later resume removes only the owned label. |
| Lose a status or description edit with conflicting evidence | The writer holds the operation for inspection. Recovery checks the external state without a second edit. |
| Interrupt the local receipt after Linear accepts a response | Restarting the receiver and ansi finds one activity by UUID and runs only the new follow-up. |
| Return a different activity author | A queued worker stays blocked. Another issue receives its receipt. A targeted recheck resolves the hold when the expected activity is visible. |

The idle test expired the access token and woke the writer with no work.
It observed zero requests in 1.1 seconds. A signed webhook then produced
one token refresh, one rate-limited `Send`, a timer-driven retry and the
answer. The next 1.1 seconds had zero requests. The trace contained no
issue, comment or activity discovery calls.

The activity create and lookup, delegation read, board update, project
create and lookup, Work log update and child creation operations
validated against [Linear's SDK schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql).
The loopback service honors the submitted UUID. Hosted behavior still
needs the [test below](#verify-activity-identity-in-a-disposable-session).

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

The [GitHub App tests](../tests/live/test_repositories.py) open a draft
against a disposable local repository, send the same signed inline comment
twice and check for one new commit on that branch and a link in Linear.
The runtime test uses mounted Git tools with a scripted model. The VM test
also runs the guest commands. GitHub API responses come from fixtures.
Local Git tests cover subsequent revisions, interrupted pushes, concurrent
human updates, changed PRs and read-only watches.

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

## Delegated questions

[Workflow tests](../tests/live/test_workflow.py) run the installed listener
and a scripted model against a temporary Linear API. With Work logs off
they inspect every issue mutation and reject any field except `stateId`, `addedLabelIds` and
`removedLabelIds`. The fixture deliberately puts the review state first
and uses custom names.

The test delegates a question, starts an independent mention on the same
issue, restarts ansi and requests a revision in the original thread. Only
the two delegated turns move the issue. Other cases include duplicate
handoffs, a lost mutation response, Stop during verification, removal of
the delegate, terminal states and a pre-existing blocker label.

## Clarification and restart

[Clarification tests](../tests/live/test_clarification.py) use the JSON
export task to verify that the question and wait share a completed attempt
in the ansi journal. They check the mounted helper and invoke the same
wait action over 9P with its filter. The guest shell stays disabled.

While the first issue waited, another issue received an answer. The tests
restarted the runtime and receiver, reopened SQLite and delivered a signed
free-text prompt. The model received one `runtime.wait.matched` turn with
the original brief, question and reply. A later follow-up arrived once as
`linear.reply`. Other cases cover two early replies, a repeated delivery,
another sender, another thread, a second decision and a missing or
misdirected wait.

## Work log and sub-issues

The [checkpoint tests](../tests/live/test_work_log.py) delegate the packing
list brief, restart the receiver and runtime, and answer the question.
The model sees the previous snapshot on its next turn. The test inserts
human text above and below the log during execution. After the decision
and a test coverage review there is one section with the original thread
URL. The formatted brief, link, checklist and footer are intact.

The [renderer tests](../tests/test_worklog.py) cover exact whitespace,
duplicate headings, a missing section and a digest mismatch. A modified
section in the integration test leaves the human version intact and adds
the new snapshot to the existing reply. A lost mutation response followed
by a human replacement causes no second write. Stop during the final
read prevents both description edits and child creation.

With creation enabled, the server accepts a child and drops its response,
then does the same for the parent edit. The receiver finds both effects
on the next read. A repeated child status webhook refreshes the parent
once with no model turn. A later policy change cannot promote a saved
proposal into an automatic creation. The tests use no live Linear data.

## Stopping work

The [Stop tests](../tests/live/test_stop.py) send signed controls while a
request is queued, a worker is running, a question is waiting or the writer
is checking the delegate. They inspect the ansi journal and `ansi ls --json`
after a restart. The saved wait disappears, the subtree cancellation is
recorded once and no model turn handles Stop. Two tests share an issue
between a parked question and an active mention and stop each in turn.

In a separate local check, closing an issue twice with both conversations
active produced one `ansi.job.cancelled`, one `runtime.attempt.cancelled`
and one `runtime.wait.cancelled`. Neither conversation sent a reply.
A new mention on the same issue received an answer.

The [listener’s cancellation adapter](../src/ansi_coworker/bridge/cancellation.py)
uses the trusted runtime socket. The pinned SDK splits a session ID such as
`agent/liaison/linear-org-issue` at each slash. The adapter sends the ID as
one 9P walk component to `sessions/<id>/ctl`. It uses a private SDK connection
method, so run these tests when upgrading ansi. A run-specific cancellation
preserves a different thread’s wait. A subtree cancellation covers the
session and its children when no other conversation is active.

Another test holds a worker result across undelegation and a new handoff.
Only the new handoff can publish. Removing team access blocks a read and
a queued response. Revocation during OAuth prevents an old callback from
reinstalling the app. A [project test](../tests/live/test_projects.py)
loses the reply to a project creation already accepted when Stop arrives.
The confirmation flags the uncertain outcome and restart sends no retry.
The GitHub MCP stays read-only. The sample worker has a
dedicated session and a separate sandbox for running tests.

## Tested packing-list patches

The [patch tests](../tests/live/test_patch.py) use a fresh Git repository
with the three unmodified sample files. A scripted liaison asks about
empty input and stages the native wait. The test restarts the receiver
and runtime, then replies with the empty-array decision and a Unicode
requirement. A scripted specialist returns source and tests over the
installed listener. The host checks out only the approved inputs. A
local edit to the source stays untouched.

The checks run with system Python 3.13 inside Bubblewrap 0.12.0. The host
runs the original tests independently, runs discovery with the proposed
tests, then invokes the CLI with and without `--json`. It checks empty
output, `café`, `帽子`, a space-containing item, order and duplicates.
The tests also exercise the zero-byte decision, broken output, read-only
mounts, hidden host files and environment, and oversized process output.

The loopback file service accepts a signed PUT without an OAuth header.
The reviewer test follows the private link in the Linear response,
checks the digest and runs `git apply --check`. A follow-up receives the
previous implementation. The test applies that revision directly to the
original base and compares both files and the untouched text tests.
Another issue completes while the first specialist is blocked. A mention
cannot launch a worker. Stop cancels a specialist or a running sandbox.
The host establishes a separate process group before Bubblewrap forks.
The startup test exercises Stop at several points during launch.
Removing the project after upload preparation prevents the PUT. A failed
check or upload leaves the issue In Progress.

The delegation query, project lookup and private upload mutation validate
against Linear's [GraphQL schema](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql).
The local model provides fixed answers and never runs a guest shell.
These tests exercise the host sandbox, journal, routing and HTTP delivery.
Real model behavior and Linear storage permissions still need a live check.

## Draft PRs and signed checks

The [11 publishing tests](../tests/live/test_drafts.py) use disposable
local Git clones behind a loopback GitHub API. The fixture commits the
bytes from the receiver's request to the requested branch and verifies
the expected parent. It checks the source, tests, unchanged default
branch and sandbox results. The model and Linear API are local fixtures.
No publishing credentials are needed to repeat these tests.

- Losing all three write responses leaves one branch, one commit and one
  draft PR. A check can arrive before the PR response. Restarting after
  a lost PR response recovers the draft even without the read plugin.
- The signed webhook tests cover success, failure, delivery replay, a new
  delivery ID for the same run, a bad signature and mismatched repositories,
  PRs, apps, checks or revisions. The current head advances once.
- A revision during CI updates the same draft. The old result is ignored.
  An unexpected human push blocks publication. A mention, undelegation
  and Stop prevent subsequent writes. Stopped jobs ignore later CI events.

The four GraphQL operations in [the host adapter](../examples/packing/src/coworker_packing/drafts.py)
validate against [GitHub's schema](https://github.com/octokit/graphql-schema/blob/main/schema.graphql).
The [sample workflow](../config/packing-ci.yml) passed actionlint 1.7.12.
The installed listener and Linux sandbox ran locally. No GitHub Actions
runner or provider webhook was involved.

## Collect delivery receipts

On a dedicated test installation, run `make receipts` in the reviewed
checkout as the foreground operator with `ANSI_LINEAR_STATE_DIR` set.
For systemd use `sudo "$admin" local receipts`. Run it before teardown.
The [reader](../tests/live/receipts.py) takes one read-only SQLite snapshot.
It sends no requests, changes no delivery state and prints no provider IDs
or bodies. See a [sample report](evidence/walkthrough.json).

Each entry represents one recorded Linear request in acceptance order.
Thread numbers start at one in each report. `deliveries` counts distinct
delivery IDs mapped to the request. Replays with the same ID do not
increment it. `resumed` means the listener matched a native wait.
The activities include receipts from the linked worker and final handoff.
Times are milliseconds from local acceptance to recording each receipt.
Queue and unresolved counts cover the whole installation and can overlap.

An empty activities list can mean work is still in flight. Compare the
snapshot with provider delivery history, visible replies and issue history.
Only those observations can establish missing webhooks or extra visible
writes. Inspect held effects with [the recovery guide](linear.md#recheck-one-operation).
Keep raw diagnostics private.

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
WHERE o.kind IN ('thought','response','elicitation','error')
ORDER BY i.rowid, o.position;'
```

Record whether the first receipt met both limits, whether the response
appeared exactly once in the right thread, whether a follow-up used that
thread, whether the human assignee stayed put on delegation and whether
issue fields and sample files stayed unchanged for a question.

For an opt-in smoke check, use a reviewed checkout on that disposable
deployment after both replies arrive. As the service user, set
`ANSI_LINEAR_STATE_DIR` and supply the `Linear-Delivery` header values for
the mention and a follow-up from the same person in the same thread.

```sh
LIVE_READBACK=yes MENTION_DELIVERY="$mention_delivery" \
  REPLY_DELIVERY="$reply_delivery" make smoke-live
```

The [check](../tests/live/smoke.py) refuses CI. It opens the local database
read-only, checks the two completed advice turns and uses the installed
app's unexpired token for two activity lookups. Each remote reply must
match the recorded author, thread, ID and content. It sends no messages,
performs no refresh and prints no IDs or bodies. Keep live state and
credentials away from pull request checkouts.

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

### Verify activity identity in a disposable session

Use the app identity and a disposable test issue. Keep the token and
activity content private. These checks can produce visible activities.

1. Use the [receiver's `ACTIVITY` mutation](../src/ansi_coworker/bridge/linear.py)
   to send one test `thought` with a fresh UUID v4 and the test
   `agentSessionId`. Record whether Linear returns the supplied UUID.
2. Read that UUID with `LOOKUP`. Check the session, app author, archive
   status, type and Markdown body. Repeat with a selection elicitation
   and compare the signal and options.
3. In the disposable session only, repeat the exact test mutation with
   its original UUID. Record the HTTP status, GraphQL error code or
   returned ID and number of visible activities. Never assume that the
   provider deduplicates a create based on its schema.
4. On another test issue, stop the receiver after a write reaches Linear
   and before its local receipt commits. Restart both processes with the
   same state. Use [the recovery commands](linear.md#inspect-and-recover)
   to check the original operation and confirm a single visible result.
   Repeat with a board edit. If visibility is uncertain, leave it held.

### Verify delegation in a test team

1. [Preview and enable the workflow](linear.md#enable-delegated-board-updates)
   for a test team. Prepare two Todo issues with a human assignee and a
   question about the sample CLI. Record the original owner, status and
   labels privately.
2. On the first issue select the app from the assignee picker. On the
   second, use the authorized human's Linear GraphQL client to set only
   `delegateId` to the app user UUID returned by installation. Keep
   `assigneeId` out of the input.

   ```graphql
   mutation Delegate($issue: String!, $agent: String!) {
     issueUpdate(id: $issue, input: {delegateId: $agent}) {
       success
       issue { assignee { id } delegate { id } state { name } }
     }
   }
   ```

3. Check that the human stays assigned and both issues move through
   In Progress to In Review. Inspect the history even if the answer was
   quick. A new mention on each issue should receive advice and leave
   the board alone. A revision from the delegating person in the first
   thread should return that issue to In Progress and then In Review.
4. Compare the session's creation time to the latest history entry
   changing the delegate. Verify that only one entry matches the human,
   app and time window. A missing match must leave the issue untouched.
   Record whether a source comment, human author or source metadata
   distinguished the mention. Keep only relative times, field presence
   and pseudonymous IDs. Never publish raw payloads or credentials.
5. [Stop a thread](linear.md#stop-a-thread-or-revoke-access) while a
   question is waiting. Check for one confirmation, no further replies
   and no board change. Verify another mention still answers. Repeat
   during a turn, this time removing the delegate, then closing the
   issue. Neither action should generate a confirmation or a late answer.
6. On the disposable installation, remove team access while ansi waits.
   Verify the wait clears and later prompts are rejected. Reauthorize,
   start a fresh mention and restore the test settings.

The receiver never initiates delegation. Run the mutation above only
from the human's test client. Then run the [restart walkthrough](linear.md#answer-a-question-after-a-restart)
with the real app and model. Verify the guest can run `linear-turn`, the
thread shows a free-text question, and the reply resumes it exactly once.

### Verify the Work log in a disposable team

1. [Enable the Work log](linear.md#keep-a-work-log) and repeat the JSON
   walkthrough. Check the real link opens the correct thread. Edit a
   checklist above the section during the wait. Confirm it survives the
   next checkpoint. Check the rendered Markdown on a second update.
2. Edit a line inside the section and ask for a revision. Verify the app
   preserves your version and includes its proposed update in the thread.
3. Use a fresh parent for the
   [sub-issue walkthrough](linear.md#coordinate-sub-issues). Check that
   proposals alone create no issues. With creation enabled in the test
   team, verify each child’s parent, team and link. Change one child’s
   state and check the parent refreshes without a new turn. Redeliver
   the signed event and confirm there are no duplicate children or posts.

### Verify the patch with a test team

Follow [Deliver a tested patch](linear.md#deliver-a-tested-patch) from a
fresh sample. Check that the real model asks and waits, then supplies a
working change. Verify the app can prepare a private upload and that its
storage host and required PUT headers match the configured allowlist.
Avoid logging the signed URL. Open the link as a second authorized team
member and verify that a signed-out browser cannot read it.

Compare the digest, inspect the diff and apply it in a disposable checkout
at the reported commit. Repeat the commands in the reply after review.
Request a revision in the same thread. Check the original patch stays
available and its replacement applies to the original base. Verify the
human assignee is unchanged and no GitHub credentials were needed.

### Verify publishing in a disposable repository

Follow the [draft PR walkthrough](draft-pr.md) with a fresh repository,
an installation token scoped to that repository and a test Linear project.
Confirm the repository and draft destination in the question before
answering. Compare the PR head, check run and Work log. Check that the
draft stays open and the default branch stays unchanged.

Redeliver a successful check and confirm that it produces no extra
reply. Request a revision, redeliver the previous check while CI runs
and confirm that only the new head can advance the issue. For a failure
test, configure the disposable repository's CI to fail before pinning
the base. Check that the issue stays In Progress and links to the failed
run. Stop another waiting job and redeliver its check. Verify no further
publication, response or board change.
