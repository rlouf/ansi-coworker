# Get a real answer in Linear

For a first installation, follow [the quickstart](quickstart.md). This
reference covers additional permissions, configuration and recovery.

This guide connects one Linear OAuth app, one test team and one dedicated
ansi runtime on a Linux host. Linear displays the final `agentActivityCreate`
response in the session's thread. You can also enable [delegated board
updates](#enable-delegated-board-updates), a [Work log](#keep-a-work-log),
[tested packing-list patches](#deliver-a-tested-patch), [draft PRs and CI](draft-pr.md),
[PR wakeups](#watch-a-pull-request)
and [project creation](#create-a-linear-project) for selected people.
The receiver posts to the agent thread. The sample worker returns a
private patch by default. Publishing a GitHub branch requires a separate opt-in.

## Test before installing

From a Linux checkout, start with Python 3.11+, [uv](https://docs.astral.sh/uv/),
Make and Git. Only dependency setup needs internet access.

```sh
make test-setup
make test-offline
```

See the [test profiles](verification.md#run-the-regression-suite) to check
the released ansi listener, the guest skill or the optional draft PR publisher.
For the full suite including both read plugins, first
[verify the MCP call hooks](runtime.md#verify-mcp-call-hooks).

```sh
make test-live
```

This installs the pinned SDK and receiver dependencies. The tests use
temporary home directories, a signed HTTP fixture, local OAuth and GraphQL
endpoints, the installed listener and a scripted chat-completions server.
The shell controller rejects all commands. The MCP tests use a temporary
profile, a loopback Linear endpoint and a GitHub stdio fixture. No live
credentials, model or VM are needed. The interruption tests deliberately
log retries and held operations. The optional patch tests run Python in real Linux sandboxes.
Install Bubblewrap and util-linux to include them. Check for skipped tests
on hosts without Bubblewrap.

## Set up the host

For a persistent installation, follow [the systemd deployment guide](deployment.md).
It covers the trusted plugin, HTTPS, reboot test, offline backup and recovery.
The foreground commands below are for an interactive test.

For live use, choose a dedicated account with a KVM-capable host, persistent
local storage and a configured [default ansi model](https://github.com/rlouf/ansi/blob/v0.11.0/docs/models-and-environment.md).
Use a model approved to see the issue text and thread context. Only invite
people who may share context with other readers of the same issue.
On Linux, use the [matching boot bundle](runtime.md#linux-guest-boot).

Run these commands from the repository root in each terminal. Keep the
same state directory paired with the same ansi journal across restarts.

```sh
export PATH="$PWD/.venv/bin:$PATH"
export ANSI_LINEAR_STATE_DIR="$HOME/.local/state/ansi-coworker"
export ANSI_LINEAR_WORKSPACE="$HOME/.local/share/ansi-coworker/work/live"
```

Prepare the workspace once, before starting either process. For an existing
installation, [remove the previous plugin names](#upgrade-an-existing-installation)
first.

```sh
umask 077
mkdir -p "$ANSI_LINEAR_STATE_DIR"
uv sync --locked --extra runtime --extra live --group example
make prepare-live
mkdir -p "$ANSI_LINEAR_WORKSPACE/plugins"
cp -R examples/packing/live/. "$ANSI_LINEAR_WORKSPACE/"
(cd live && ansi plugins install ../plugins/liaison-listener --no-connect)
(cd "$ANSI_LINEAR_WORKSPACE" && ansi doctor && ansi agents graph)
```

The [liaison-listener manifest](../plugins/liaison-listener/plugin.yaml) lives outside `live/`.
A workspace copy shadows the trusted installed plugin and prevents
startup. Install only after reviewing the host command. The listener runs
only in the directory named by `ANSI_LINEAR_WORKSPACE`. It uses the private
`ANSI_9P_SOCKET` supplied by ansi. Leave runtime HTTP disabled.

`make prepare-live` copies the three original sample files into
`examples/packing/live/reference/`. Use an empty, dedicated `work/` directory on first
install. The VM mounts that parent and needs a project **below** it.
Keep the checkout, credentials and all other files outside this mount.
The sandbox protects the reference and project definitions.
The [liaison](../live/agents/liaison.md) has two optional read grants.
Keep `live/` disposable and free of credentials. The model still has its
sandbox shell and scratch space. Do not start the listener in the editable
exercise workspace.

## Upgrade an existing installation

Stop the runtime and run `(cd live && ansi plugins list)` in its dedicated
profile. Remove only the previous names you installed from this checkout.
Installing a new name leaves the old listener registered, and two listeners
would compete for the same socket.

| Previous plugin | Remove before upgrading | Install from this checkout |
| --- | --- | --- |
| `linear-bridge` | `(cd live && ansi plugins remove linear-bridge)` | [`liaison-listener`](#set-up-the-host) |
| `linear-github` | `(cd live && ansi plugins remove linear-github)` | [`github-reads`](#connect-github) if using GitHub reads |

Run the host setup above, then install the optional GitHub plugin if needed.
Leave `linear-reads` installed. Keep the same state directory, runtime journal,
credentials and webhook settings. Existing PR watches are stored in the
state directory. Verify the installed names before restarting the runtime.

## Choose data sources

The example works without either MCP connection. A mention, a follow-up
and a reviewed project draft use the Linear **app**. Its signed webhooks
wake the listener. The receiver uses the app identity to post activities,
manage delegated status updates, maintain a Work log, create linked
sub-issues and submit an approved project. These operations need the original thread,
a verified person and durable retry state.

For additional context, ansi mounts read tools during a turn. The listener
never uses these tools to scan for work. Use a dedicated host account
with a clean `~/.ansi` profile. **Existing plugins named `linear-reads` and
`github-reads` in that profile are available to the liaison.** Check
`(cd live && ansi plugins list)` before starting. All allowed requesters, readers of the resulting threads
and the model provider must be allowed to see the connected data. The
agent uses shared credentials and cannot verify each reader's membership.

## Connect Linear reads

Use [the pinned ansi release](runtime.md#verify-mcp-call-hooks) and
the [linear-reads plugin](../plugins/linear-reads/plugin.yaml) in this
checkout. It connects directly to `https://mcp.linear.app/mcp` with the
`read` OAuth scope. The receiver keeps its own app credentials for
webhooks, replies and approved project creation.

**Use a dedicated Linear reader account.** ansi stores MCP accounts by
server hostname. A profile that already uses `mcp.linear.app` can reuse
that account even when the plugin has a different name. Restrict the
reader to data everyone in the pilot may see. Skip this connection if
you cannot scope that account safely.

After setting up the host, review the [policy](../src/ansi_coworker/bridge/linear_policy.py)
and install from the repository root. Inspect accounts before connecting.

```sh
make check-hooks
(cd live && ansi plugins install ../plugins/linear-reads --no-connect)
(cd live && ansi plugins accounts linear-reads)
```

On a clean profile, run the first command below and authorize the reader
in the browser. Skip that command if the correct account is already
connected. If you see a personal account, switch to a clean runtime
profile before continuing.

```sh
(cd live && ansi plugins connect linear-reads)
(cd live && ansi plugins show linear-reads)
(cd live && ansi plugins doctor linear-reads)
```

Verify the reader, both hooks and the [eight read tools](../plugins/linear-reads/HELP.md).
The liaison has no grant for the bundled `linear` plugin. When upgrading,
sync the runtime and live extras again, install `linear-reads` as shown
above and restart the runtime. An existing `linear` install can stay in place.

The [shared host checks](../src/ansi_coworker/bridge/read_policy.py) require
an active root liaison session before dispatch and the same request when
the result returns. Stop, revocation and superseded turns withhold late
results. The host checks issue and team IDs against the installation and
thread stored by the receiver.

| Reads | What limits them |
| --- | --- |
| `get_issue`, `list_comments` | The issue that started this request. |
| `list_issues`, `list_projects`, `list_documents` | The installed team ID. Issue and project queries exclude subteams. |
| `get_project`, `get_document`, `list_teams` | The reader account's visibility. These tools lack a team ID filter. |

After registering the app, try **@ansi What are the open issues in this
team's export project? Link to the issues.** Check the links and confirm
the agent replied in the original thread. No read can approve a project
or post a reply.

## Connect GitHub

For an existing wizard installation, run
[`./ansi-coworker setup --github`](setup.md#connect-github). Select **GitHub
App** to clone, edit and open drafts across installed repositories.
The following instructions cover manual read-only installations.

Start with [the pinned ansi release](runtime.md#verify-mcp-call-hooks).
Install the official [GitHub MCP Server v2.3.0](https://github.com/github/github-mcp-server/releases/tag/v2.3.0)
as `github-mcp-server` on the runtime host's `PATH`. Verify the downloaded
binary against its published checksum. Test the mounted tools against a
local API fixture before adding credentials.

```sh
make test-github
```

Live GitHub reads require authentication, including reads of public
repositories. Restrict a [fine-grained token](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens)
to one repository with **Read-only** Contents, Issues and Pull requests.
Have a secret manager supply `GITHUB_PERSONAL_ACCESS_TOKEN` to the runtime
process. For a manual start, you can store only the token in a private file
owned by the runtime user at `$ANSI_LINEAR_STATE_DIR/github.token`, mode 0600.
Keep tokens out of the guest, plugin manifest, shell history and issues.

In the terminal that will start `ansi runtime serve`, set the repository
and token on every start. Skip the first two lines if a secret manager
already set the token. With `liaison-listener` installed during host setup,
install `github-reads` once. The listener includes the repository name
in the question and follow-up events.

```sh
GITHUB_PERSONAL_ACCESS_TOKEN=$(cat "$ANSI_LINEAR_STATE_DIR/github.token")
export GITHUB_PERSONAL_ACCESS_TOKEN
export ANSI_LINEAR_GITHUB_REPO=owner/disposable-repo
(cd live && ansi plugins install ../plugins/github-reads --no-connect)
(cd live && ansi plugins show github-reads)
(cd live && ansi plugins doctor github-reads)
```

Check for both `before-call` and `after-call` in the output. The
[`github-reads` plugin](../plugins/github-reads/plugin.yaml) starts
`github-mcp-server stdio --read-only --tools …` directly. GitHub supplies
the schemas and implements the five reads under `/tools/github-reads/`.
The local server receives ansi's caller metadata. The token is available
to the server and the trusted host policy. **After token rotation, restart
the runtime and, if PR wakeups are enabled, the receiver with the new
environment.** The server can stay connected across calls.

The [host policy](../src/ansi_coworker/bridge/github_policy.py) uses
[ansi's call hooks](https://github.com/rlouf/ansi/blob/v0.11.0/docs/plugins.md#mcp-call-hooks).
It requires the configured token, the exact repository and an active root
liaison session. It passes the request ID privately between checks.
Stop, revocation or a new turn on the same issue discards a late result.
Errors, binary content, files above 96,000 bytes and responses above
256,000 bytes are withheld. The plugin cannot publish changes.

The doctor checks discovery. To test access, ask **@ansi Which test in
GitHub covers an empty packing list? Link to the source.** Follow up with
**What files does PR #1 change?** For the sample repository expect a link
to `examples/packing-list/test_packlist.py` and an answer based on the
PR's changed files.

## Watch a pull request

After [starting a Linear thread](#ask-and-follow-up), reply with the exact
text `watch PR owner/repo#42`, using your repository and PR number.
The single-repository connection also accepts `watch PR #42`. Once ansi confirms
the watch, the connected GitHub user's new comments, inline comments and
submitted reviews wake the same issue session automatically. No GitHub
mention is needed. The agent replies in that thread with a link to GitHub.
Reply `unwatch PR owner/repo#42` there to stop. The commands work
on follow-ups from allowed Linear users. A link in the issue description,
a model response or text on GitHub cannot subscribe a thread.
With owner feedback enabled, drafts opened through the GitHub App
automatically link to their originating threads. [Request a change on the
draft](setup.md#review-a-draft) to have ansi push a follow-up commit.
The [Linux packing-list example](draft-pr.md) also supports automatic linking.

### Configure the optional webhook

1. Choose one GitHub repository. Make sure readers of the Linear thread
   and the model provider may see its review content. Put these settings
   in the receiver's private [environment file](../config/linear.env.example).
   Use a fresh secret, for example from `openssl rand -hex 32`. Supply the
   same personal token used for [GitHub reads](#connect-github) from your
   secret manager. If using the private token file, include the last line.

```sh
ANSI_LINEAR_GITHUB_REPO=owner/repository
GITHUB_WEBHOOK_SECRET=replace_with_a_new_random_secret
GITHUB_PERSONAL_ACCESS_TOKEN=$(cat "$ANSI_LINEAR_STATE_DIR/github.token")
```

2. Add `/webhooks/github` to the [HTTPS proxy](#register-the-app) path
   list. Forward the original request body and the `X-Hub-Signature-256`,
   `X-GitHub-Event` and `X-GitHub-Delivery` headers. Reload the receiver's
   environment and restart `ansi-coworker serve`. When upgrading, also
   restart the runtime with the new event schema, agent and listener.
3. In the repository's **Settings → Webhooks → Add webhook**, use
   `https://ansi.example.org/webhooks/github` with your own host, choose
   `application/json`, enter the same GitHub secret and leave SSL
   verification enabled. Select the three individual events below.
   Check for a successful ping under **Recent Deliveries**.

| GitHub subscription | What wakes the agent |
| --- | --- |
| Issue comments | `issue_comment.created` on a watched PR, including conversation replies |
| Pull request review comments | `pull_request_review_comment.created` with the file and line when available |
| Pull request reviews | `pull_request_review.submitted` with an approval, request for changes or comment |

At startup the receiver calls [`GET /user`](https://docs.github.com/en/rest/users/users#get-the-authenticated-user)
once with that token. Both the feedback author and webhook sender must
match the returned numeric user ID. This works for an organization-owned
repository and survives username changes. If identity verification fails,
Linear stays online and owner feedback deliveries get HTTP 503. Check the
token, restart the receiver and redeliver the failed events. Signed
[CI events](draft-pr.md) work independently of the personal read token.

Each distinct comment or review produces one turn. A review with inline
comments can generate several turns. Edits, deletions, ordinary issue
comments, other users, bots, unwatched PRs and events from other repositories
are ignored. The receiver checks the [GitHub signature](https://docs.github.com/en/webhooks/using-webhooks/validating-webhook-deliveries)
and stores accepted feedback before returning
HTTP 200. Redelivery of the same feedback is safe. If the receiver was
offline, redeliver the failed webhook from GitHub. If only ansi was offline,
the listener drains the queue on restart.

### Routing and permissions

Only one live Linear thread can watch a given PR at a time. A thread can
watch multiple PRs. The receiver records the watch locally without checking
that the PR exists. The webhook provides the feedback directly. To let the
agent inspect code as well, [enable GitHub reads](#connect-github) for the same
repository in the runtime. Feedback turns cannot use the Linear read
account, create projects, post to GitHub or open a new PR.

Only the configured reviewer's feedback on an open draft that this GitHub
App installation created for that same thread can trigger a push. The host
checks the repository ID, PR number, base and branch, then requires the
branch to still point to the last commit ansi published. A concurrent push
blocks the update. A personal token or a watch on an unrelated PR grants
no write access.

The first submission reserves one exact upload for that request. After a
network interruption, retry with the same files in the same order. For a
different change, start a new request. For a reservation made before upload
digests were recorded, check GitHub for the existing branch or draft first.

If GitHub accepts a draft but the connection drops before confirmation,
`health` reports `draft_unconfirmed`. After the turn finishes, use the
`request` from the `github.draft` entry in `unresolved_writes` to look it up.

```sh
./ansi-coworker recover-draft "$request"
```

Run this in the installed checkout or the manual runtime profile with the
original GitHub App settings. It only reads GitHub and prints the URL after
matching the repository, base, branch and exact commit. An ambiguous or
missing match stays unresolved. Inspect GitHub before starting new work.
Manual recovery saves the receipt without enabling a watch. To receive
feedback, use the watch command in the original active Linear thread.

Unwatching cancels outstanding feedback for that PR. Linear Stop or issue
closure ends all watches in the affected thread. A reply already sent or
a push already in flight cannot be recalled. To disable the integration, remove the GitHub
webhook, clear the webhook settings and restart the receiver. This retires
the watches. Repeat the watch command after re-enabling.

## Register the app

1. In [Linear API settings](https://linear.app/settings/api), open an existing
   [OAuth app](https://linear.app/developers/agents) or create a private one.
   The [wizard](setup.md#connect-linear) can prefill the form. It uses **ansi** and
   [ansi.png](../assets/ansi.png), a 512 × 512 export of the
   [ansi symbol](https://github.com/rlouf/ansi/blob/v0.11.0/docs/logo/ansi-symbol-white.svg)
   on a dark background.
2. Set the exact redirect URI to `https://ansi.example.org/oauth/callback`
   and the webhook URL to `https://ansi.example.org/webhooks/linear`, replacing
   the hostname in both. Enable webhooks on the app and check
   [the event list](quickstart.md#register-the-app). Issue events can
   stop work on closure, removal or loss of delegation. Changes to a linked
   child can refresh its parent’s Work log. Neither path starts a model turn.
3. Forward the paths below to the loopback receiver over HTTPS. Include
   `/webhooks/github` only for [PR wakeups](#watch-a-pull-request). Preserve
   the request bytes, `Linear-Signature` and `Linear-Delivery`. Disable
   access logs that include callback codes, query strings or request bodies.
   With Caddy, adapt the [tested HTTPS allowlist](../deploy/Caddyfile)
   and the [proxy setup](deployment.md#configure-https-and-authorize).

4. Copy [linear.env.example](../config/linear.env.example) outside the
   checkout, then fill it in with the app credentials, webhook signing
   secret, actual redirect URI, test team's UUID and allowed human user UUIDs.
   Use Linear's **Copy ID** action. Display names, team keys and issue
   identifiers are unsuitable for authorization.

```sh
install -m 600 config/linear.env.example "$ANSI_LINEAR_STATE_DIR/receiver.env"
```

Only the receiver and admin commands need this file. Keep the directory
private (mode 0700). It holds SQLite state including plaintext rotating
credentials, normalized question text and public responses. Protect the
host, journal and backups accordingly.

## Authorize and run

In the receiver terminal, start the HTTP service. It can accept requests
while ansi is stopped.

```sh
set -a
. "$ANSI_LINEAR_STATE_DIR/receiver.env"
set +a
ansi-coworker serve --port 8787
```

In another terminal with the common variables set, generate the install link
in a subshell. Open it privately as a workspace admin and select only the
test team. There is no public install endpoint.

```sh
(set -a && . "$ANSI_LINEAR_STATE_DIR/receiver.env" && ansi-coworker authorize)
```

The [authorization code flow](https://linear.app/developers/oauth-2-0-authentication)
uses an app actor, S256 PKCE and a one-use state valid for ten minutes.
Generating a new link invalidates the previous one. The callback checks
`viewer.id`, organization and exact team access. The pilot requests
`read` for identity and access checks, `write` for activities, optional board
updates, Work logs, sub-issues, private patch uploads and approved projects,
`app:mentionable` for mentions and `app:assignable` for the delegate
picker. The write scope is broad. Verify the minimum grant in the test
workspace before expanding access. Personal API keys cannot post agent
activities.

In the second terminal, start the dedicated runtime without the receiver
environment. Keep both services running.

```sh
cd "$ANSI_LINEAR_WORKSPACE"
export ANSI_SHELL_WORKSPACE_ROOT="$(dirname "$PWD")"
ansi runtime serve
```

## Ask and follow up

1. On a disposable test issue, choose the app from the mention menu in a
   comment. Ask **@ansi What does packlist print with no arguments?**
   Expect a brief acknowledgement followed by one answer. The loop in
   [main](../examples/packing-list/packlist.py) runs zero times, so stdout
   is empty.
2. Reply **Does that include a newline?** in the same thread. The answer
   should be no. Verify the app authored both replies. Compare the issue's
   state, description, human assignee, delegate and reference files with
   their starting values. An unrelated comment should start zero turns.
3. In a separate test, delegate from the assignee picker. Verify the human
   remains the assignee and the app becomes the delegate. Start another
   mention on that issue. Both triggers arrive as `AgentSessionEvent.created`.
   By default, both threads receive advice only. After enabling the workflow
   below, only the verified delegation can change the board. To implement
   the example, enable the [sample worker](#deliver-a-tested-patch) separately.
4. Choose **Stop** in one running session. Check that you receive one
   confirmation and that the other thread still answers.

## Stop a thread or revoke access

Use the **Stop** button in the Linear agent session. Typing “stop” in a
comment sends ordinary text. The receiver checks the signed
[Stop signal](https://linear.app/developers/agent-signals) and sender
before interpreting any text or project approval. No model turn is needed.

| What you do | What stops |
| --- | --- |
| Choose **Stop** | That conversation, including its unanswered question, queued changes, pending project approval and linked PR watches. Start a fresh mention for a new question. |
| Remove ansi as delegate | Work tied to the verified handoff. Independent mentions can continue. Delegate again to start fresh work. |
| Complete, cancel, archive or remove the issue, or move it out of the team | Every affected conversation on that issue. Other issues continue. |
| Remove the app’s team access or revoke the app | All work for this installation, including reads and unsent confirmations. Restore access, authorize the app again and reapply any workflow mapping you want to use. Old threads stay stopped. |

The receiver immediately blocks further reads and queued writes for the
affected work. Stop itself leaves the board as you set it. Once the listener
has canceled the work, the receiver sends one confirmation if it still has
access. It flags any request already sent to Linear whose outcome is
uncertain. Check the issue or project list before retrying. Removing access
or closing an issue is silent.

The receiver remembers the latest closure time for each issue across restarts.
It ignores delayed sessions created at or before that time and sessions with
no creation time on a previously closed issue. After reopening, start a new
conversation. A late copy of the old closure cannot stop a newer session.

With the runtime offline, cancellation of a running turn or saved wait
finishes when you restart it with the same state directory. If a separate
conversation on the same issue is running, ansi lets that turn finish
before clearing the stopped thread’s wait. Later replies to the stopped
thread cannot resume it.

## Enable delegated board updates

Start with a disposable team. Install the app above, stop the receiver,
then run these commands in its terminal with the receiver environment
loaded. The preview reads the configured team's states. It saves no mapping
and sends no issue mutation. Use the same options for the preview and apply.

```sh
ansi-coworker workflow --dry-run
ansi-coworker workflow --apply
ansi-coworker serve --port 8787
```

By default the two names are **In Progress** and **In Review**. Each must
resolve to one distinct state in the team's `started` category. Order does
not matter. To use different names or disambiguate by ID, supply overrides.
The optional **Needs input** label must already exist. For example, preview
this mapping before repeating the command with `--apply`.

```sh
ansi-coworker workflow --dry-run --in-progress "Building" \
  --in-review "Ready to check" --needs-input "Blocked"
```

The receiver stores resolved IDs in its private database. A missing,
ambiguous or closed choice leaves the old mapping intact. To turn board
updates off, stop the receiver, run `ansi-coworker workflow --disable` and
restart it. Recheck the mapping after changing the team's workflow.
Upgrade the receiver, listener, agent and event schemas together.

Disabling board updates leaves an outstanding question in its original thread.
The receiver still checks the handoff before accepting the delegating person's
answer. If Linear is unavailable, the answer stays ahead of later replies.
After retries are exhausted, inspect the held `board.start` operation with
`ansi-coworker deliveries` and retry it once Linear is available.

| What happens | Effect on the issue |
| --- | --- |
| Mention, GitHub feedback or uncertain origin | Advice only. No board change. |
| A verified handoff reaches a running listener | Backlog or Todo moves to In Progress. |
| A decision blocks the answer | Ask in the same thread. Stay In Progress and add the configured label if absent. |
| A reply clears the last blocker and work continues | Stay In Progress. Remove the label only if this delegation added it. |
| A complete answer is ready | Move to In Review and remove only a blocker label this handoff added. A sample project also requires a delivered, tested patch. |
| The delegating human requests a revision in the same thread | Move from In Review back to In Progress. |
| A person accepts, closes or cancels | Leave the human's choice in place. |

### How the receiver checks delegation

The [host check](../src/ansi_coworker/bridge/workflow.py) runs on a queued
turn and again before each delegated board update, activity or project
creation. It reads the session,
current delegate and recent issue history using the installed app. A human
comment, source comment, external source metadata or prior mention context
keeps the session in advice mode. The creator must be a human in
`LINEAR_ACTOR_IDS`. Only that person can resume the delegated work.

Linear uses the same [created event](https://linear.app/developers/agent-interaction)
for both paths. This example requires a single matching change of delegate
by the creator to the installed app in the five seconds ending at session
creation, among the most recent 50 history entries. Once the receiver
verifies the handoff, it follows older pages as needed to check the same
handoff before writing. Unrelated edits can move the handoff beyond the
first page. An incomplete read withholds the write and can be retried.
The comparison uses Linear timestamps, independent of webhook delays. This is a conservative matching
rule to verify in your test team. Linear does not guarantee this timing.
Missing or ambiguous evidence means no board write. One history ID can
authorize one thread only. A later handoff gets a different ID.

Only the receiver can send `issueUpdate`. It supplies the issue ID from the
verified thread. The basic mapping allows only a mapped state or label
change. The Work log option adds a separate description update. Neither
operation writes `assigneeId`, `delegateId` or a complete label list.
The read and mutation are separate API calls. Stop cannot recall an update
already sent to Linear. The live example supports questions and revisions.
It leaves file edits and final acceptance to a human.

See the [picker and API checks](verification.md#verify-delegation-in-a-test-team)
before enabling this on real work.

## Keep a Work log

Use this for delegated work that takes several turns. To see the example
offline first, run `make demo`. In Linear, stop the receiver, load the
receiver environment and preview the workflow with the option below.
Repeat your team's state and label overrides on every invocation. Applying
a mapping replaces the previous settings.

```sh
ansi-coworker workflow --dry-run --work-log --needs-input "Needs input"
ansi-coworker workflow --apply --work-log --needs-input "Needs input"
ansi-coworker serve --port 8787
```

Omit `--needs-input` if you do not use that label. Run the
[JSON export walkthrough](#answer-a-question-after-a-restart). While the
question is open, add a link or checklist above the Work log. After your
reply the brief and your edit should remain, with one updated section
and a link back to the original discussion. A typical snapshot follows.

> **Work log**
>
> **Plan** — Keep the current text output and add optional JSON export.
>
> **Decisions** — Empty JSON lists produce `[]`. Unicode must round-trip.
>
> **Evidence** — `test_preserves_unicode` covers the text path. JSON coverage is still missing.
>
> **Next** — Review the empty-list and Unicode regression cases.

The agent supplies a short snapshot only at a decision, blocker or
reviewable milestone. The receiver gets the discussion URL from Linear.
An unchanged section costs no description write. Short answers, mentions,
GitHub feedback and project drafts leave the description alone.

### What happens when someone edits the issue

The receiver reads the current description and handoff immediately before
writing. It appends a single `## Work log` the first time and saves the
owned text through its discussion link and a SHA-256 digest. Later edits
replace just that exact section in the latest Markdown. Text before and
after it passes through unchanged. An existing unowned heading, a missing,
duplicated or edited section, or an unverifiable write sends the snapshot
in the existing question or answer instead. Check the discussion before
restoring the last version of a section you want ansi to manage again.

**Concurrent edits have a race window.** Linear’s
[`issueUpdate` input](https://github.com/linear/linear/blob/master/packages/sdk/src/schema.graphql)
replaces the full description and provides no version check. An edit
between the final read and mutation can be overwritten. Linear can also
normalize Markdown. For heavily edited issues, leave `--work-log` off.
After a lost mutation response, ansi checks for the intended section
before recording success. It never blindly repeats the replacement.

### Coordinate sub-issues

Ask for independently reviewable outputs in the delegated thread. For
example, ask ansi to propose separate issues for JSON encoding and CLI
regression tests. By default these are suggestions in the Work log or,
when logs are disabled, the reply. To let the receiver create them
automatically, explicitly add `--create-subissues` to **both** workflow
commands above. Only enable this for people you trust to create issues.
There is no additional approval step for each child.

The host accepts up to three titles per checkpoint. It fixes the parent
and team from the verified delegation and links each new child back to
the discussion. The receiver reserves a UUID per parent and title,
ignoring case and repeated whitespace. Reuse the same title for retries.
A materially different title counts as another output. The host checks
the saved ID on the parent after an interrupted creation. Check Linear
before manually recreating an unverified child.

The parent lists the linked children and their current states. A signed
child state change triggers a fresh parent read and a log refresh, without
a model call or a recurring query. Moving a tracked child away removes
its link. Stop or loss of delegation also stops refreshes. Reapply the
mapping without `--create-subissues` to return to proposals, or omit both
options to stop editing descriptions. Existing issues stay in Linear.

## Answer a question after a restart

After [enabling delegation](#enable-delegated-board-updates) in a test team,
outside any project configured for patches,
create a Todo issue with this brief and choose ansi in the assignee picker.

> Prepare an implementation brief for the packing list's JSON export in
> TASK.md. Ask me about empty output before writing the brief. Include test
> cases and leave the files unchanged.

1. Expect a question in the agent thread about printing `[]` or nothing.
   The issue stays In Progress. From `$ANSI_LINEAR_WORKSPACE`, run `ansi ls` and look for a
   session waiting on `linear.reply`. It holds no worker while you decide.
2. Ask a separate question in a new mention. It should get its own answer.
   Stop and restart `ansi runtime serve` in the same workspace with the
   same profile. Keep the receiver's state directory and ansi journal.
3. As the person who delegated the issue, reply **Use `[]` and cover
   Unicode** in the original agent thread. Free text works without a new
   mention. Check that the brief includes both requirements, the issue
   moves to In Review and the optional blocker label is gone if ansi added it.
4. Ask for a revision in that thread. It should reach the same session once.
   The example produces a brief for review. File editing is a separate step.

### How replies resume work

The [answer skill](../live/skills/answer/SKILL.md) runs
[`linear-turn --wait`](../live/skills/answer/bin/linear-turn) before
returning a blocking question. The helper uses Python 3 in the default
ansi guest. It stages a single `linear.reply` wait filtered by organization,
issue, agent session, sender and delegated mode. ansi commits the wait
and structured question together. The receiver posts one `elicitation`.
No recurring timer, model call or Linear query keeps the wait alive.

The listener stores early replies in SQLite while the previous turn
finishes. It publishes each distinct prompt once in order. A matching
reply resumes the wait. Later replies use the regular subscription. The
same issue can have several conversation threads, but only one delegated
decision waits at a time. A follow-up question can start a fresh wait.

On restart, the listener includes the original request, questions and
previous replies from the same authorized person and delegated thread.
If the history would exceed the SDK's message limit, the listener keeps
the full record locally and marks the excerpt incomplete. The agent
can ask for a concise restatement of any missing details.

## Deliver a tested patch

Use a **dedicated disposable Linear project** in the installed test team.
Every new verified delegation there follows the packing-list exercise.
Mentions, PR feedback and work in other projects cannot start the specialist.
Only the delegating human can request changes in the original thread.
The private patch path needs no GitHub connection. To opt in to a draft
PR and wait for CI, use the [GitHub publishing guide](draft-pr.md).

### Configure the project

Use Linux with unprivileged user namespaces, Bubblewrap supporting
`--disable-userns`, util-linux `prlimit` and system Python 3 at
`/usr/bin/python3`. The [worker](../examples/packing/src/coworker_packing/worker.py)
expects the Debian multiarch library layout. Setup runs a sandbox probe.
If the probe fails, leave the feature off. There is no host execution fallback.

Stop the receiver. In its terminal, with the receiver environment loaded,
run the following from the root of a trusted local ansi-coworker checkout.
Replace the project UUID with the ID of your test project. Keep the same
state and label overrides as in your [workflow](#enable-delegated-board-updates).
Omit `--work-log` on both commands to keep issue descriptions unchanged.

```sh
project='REPLACE_WITH_LINEAR_PROJECT_UUID'
base=$(git rev-parse HEAD)
ansi-coworker workflow --dry-run --work-log --sample-project "$project" \
  --sample-repo "$PWD" --sample-base "$base"
```

Check the team, project, two states, repository and commit in the preview.
Applying this mapping **authorizes private Linear file uploads** for the
sample and replaces the previous workflow settings.

```sh
ansi-coworker workflow --apply --work-log --sample-project "$project" \
  --sample-repo "$PWD" --sample-base "$base"
ansi-coworker serve --port 8787
```

Start the [runtime](#authorize-and-run) in its own terminal. Setup pins
the committed `packlist.py`, `test_packlist.py` and `TASK.md` under
[`examples/packing-list`](../examples/packing-list). Local edits and
branch movement cannot change the inputs. Keep the base commit available
to reviewers. Reapplying the workflow without `--sample-project`, changing
the profile or disabling the workflow retires existing sample threads.

### Delegate and review

1. Create a Todo issue in that project. Use **Add JSON export to the
   packing list** as the title and the following brief. Choose ansi in
   Linear's assignee picker to delegate it. Keep the human assignee.

   > Add a leading --json option to packlist.py. Preserve the existing
   > text output, order and duplicates. Ask me about empty input before
   > making changes. Send a tested patch here for review.

2. Wait for the question. Restart `ansi runtime serve` with the same
   profile and journal. Reply **Use `[]` and cover Unicode, including
   café and 帽子** in the agent thread. The liaison records the decision,
   requests a specialist and releases its turn. For zero bytes on an
   empty JSON list, explicitly request that behavior instead.
3. Expect the issue to stay In Progress during checks. Open **Download the
   patch** from the response as a signed-in Linear user. Inspect the diff,
   base SHA, test commands, results and flag behavior. The issue moves to
   In Review only after the receiver delivers the link. The optional Work
   log links to the same patch.
4. To revise, reply **Please document the flag in the CLI docstring.**
   in that thread. The issue returns to In Progress. The specialist gets
   the last proposal. Each patch is complete against the original base.
   Apply only the latest accepted patch. The reviewer decides when to close.

To check the download locally, save it as `packing-list.patch` in the
repository root. Compare the digest with the reply. In a clean checkout
at the reported base, inspect both files before running any proposed code.

```sh
sha256sum packing-list.patch
git apply --stat packing-list.patch
git apply --check packing-list.patch
```

### What the host checks

The [listener](../src/ansi_coworker/bridge/listener.py) routes
`packing.request` to a separate [specialist](../examples/packing/agents/packer.md)
session for each job. Its only output is a proposal for `packlist.py`
and `test_json.py`. The [host](../examples/packing/src/coworker_packing/patches.py)
correlates the session, triggering event and completed attempt. It
chooses the paths, commands, destination and board changes. The worker
cannot choose a repository, run a host shell or use either MCP.

Two jobs can run checks concurrently. Each gets a disposable directory
under the private state directory. Only that job's files are mounted
read-only alongside system Python and its libraries. Bubblewrap runs
with a cleared environment, private namespaces,
no network and no repository metadata. Commands have time, memory, process
and output limits. The host runs `python3 -m unittest discover -v` and
separately compares text and JSON for empty input and a list with Unicode,
spaces and duplicates. A passing run covers these cases only. Review the
code and the added tests before accepting it.

The receiver rechecks the handoff and project before starting work,
testing and uploading. It prepares a private `fileUpload`, sends the patch
bytes to the signed destination and retains the Linear asset URL. The
[upload code](../examples/packing/src/coworker_packing/artifacts.py) allows HTTPS PUTs to
`storage.googleapis.com` or `uploads.linear.app` and review links to
`uploads.linear.app`. A correlated `work.finished` event wakes the liaison
for the handoff. No polling is involved.

Failed checks or an unconfirmed upload produce an error in the original
thread. Check Linear before requesting a retry after an interrupted PUT.
Stop cancels pending work. A project move or loss of delegation retires the
thread. An upload already sent can still complete. Protect the local state
and journal as private data containing issue text, source, tests and patches.

## Create a Linear project

Set `LINEAR_PROJECT_CREATOR_IDS` in the receiver's private environment
file to a comma-separated subset of `LINEAR_ACTOR_IDS`. Use human user
UUIDs. Leave it empty to keep the installation in question-only mode.
Reload the file and restart `ansi-coworker serve` after changing access.

1. In a test issue, ask **@ansi Create a Linear project to add JSON export
   to the packing list. Keep the existing text format and test Unicode.**
2. Review the proposed name, short summary and Markdown overview. If the
   goal needs work, reply with a revision such as **Also test empty input.**
   This replaces the previous choice. You can leave the conversation and
   come back later.
3. Choose **Create project** or **Cancel** in the original thread. If the
   client does not show [selection buttons](https://linear.app/developers/agent-signals),
   send the matching command printed below the draft, including its code.
   The signed reply must come from the person who requested the draft.
4. Open the link in ansi's reply. The project belongs to the configured
   issue team and the requester becomes its lead. Linear supplies the
   default project status. This step leaves existing issues in place and
   creates no milestones, tickets, repositories or GitHub Projects.

The model supplies only the name, summary and overview. Review that text
for private information before approving it for the team's project page.
Only the host can submit `projectCreate`. A mention, a generic yes, a
quoted command and a reply in another thread cannot authorize the write.
The host checks the actor and thread again before creating the project.
If delivery is interrupted, it looks up the reserved project UUID before
retrying. Stop prevents queued writes. An in-flight API call may still
finish, so check Linear before issuing a new request.

## Inspect and recover

**Restart both processes with the original directories.** The receiver
commits the signed request and its scheduled receipt before returning
HTTP 200. If storage fails, it returns 503. The listener reuses the same
input key after an interrupted publish. It reads `journal/stream` from
`consumers/ansi-linear/cursor` and commits the resulting operations and
local cursor together before advancing `consumers/ansi-linear/ctl`.
Replaying the gap repeats the checkpoint without creating a second reply.
At startup the listener also wakes the sender for committed replies.
Both processes check their local queues at least every five seconds while
idle, so a missed notification needs no new webhook. This check makes no
provider requests and respects scheduled retry times.

Stop both processes before upgrading. Back up the private state directory
and runtime journal together. The first start migrates the queue in place.
Old unsent activities get a lookup even if their retry count is zero.
An older receiver could lose the receipt after sending.

Keep the runtime dedicated to one installation. On first connection Coworker
records a random installation ID in SQLite and as a separate
`ansi-linear-pair-…` consumer at zero in the journal. This marker never
advances. Upgrades check the previous checkpoint and a saved input when
available before pairing. Each reconnect verifies the marker and the most
recent event ID saved at publication or during replay.

**If you see `journal_mismatch` or `cursor_mismatch`, stop both services.**
Check that the receiver and runtime use the original directories. If needed,
[restore the two databases together](deployment.md#back-up-and-inspect-an-offline-restore).
Keep the original settings and restart the services. Never reset a cursor,
remove the marker or send another prompt to force recovery. When a mismatch
is detected, the listener refuses to publish or advance the journal. A live
receiver can still save and acknowledge incoming webhooks, but queued edits
and replies wait for a successful pairing.

### Check a quiet thread

The host can report a failed turn even when the model is down. It sends
one `error` to the originating Linear thread after a permanent failure or
exhausted retries. Intermediate attempts stay quiet. A question with a
native wait, work handed to the specialist and a draft waiting for CI
can all remain quiet until an event arrives.

The five-second grace period starts **after queue completion**. It never
limits a running model or a human decision. Before reporting a silent
turn the listener catches up to the local journal and checks for a
committed answer, a parked wait or a continuation. A missing reply
after a restart uses the original deadline. Stop and access revocation
withdraw pending work.

With the host account and `ANSI_LINEAR_STATE_DIR` set, check the services
and optionally trace a webhook. Use the exact `Linear-Delivery` header
or prefix an `X-GitHub-Delivery` value with `github:`.

```sh
ansi-coworker health
ansi-coworker health --delivery "$linear_delivery_id"
ansi-coworker health --delivery "github:$github_delivery_id"
```

The command reads SQLite and queries the local ansi socket once per
check. It never contacts Linear, GitHub or the model. The JSON report
omits prompts, model output, shell logs, credential values and private
asset links. Keep IDs and timestamps private. Delivery tracing starts
with requests received after the upgrade. Earlier versions stored
deduplication keys without their request mappings.

| Field | What to check |
| --- | --- |
| `listener` and `receiver` | Check the plugin installation, the dedicated runtime profile and the two processes. `last_event` can stay unchanged on a healthy idle host. A stale socket file alone never counts as a live listener. |
| `journal` | Compare the local SQLite cursor, saved ansi consumer and head. Lag is the distance from the saved consumer to the head. A null value means the live cursor could not be read. Persistent growing lag warrants inspecting the listener. |
| `work` and `incomplete` | Inspect unpublished inbox entries, running turns, local retry deadlines, parked waits, CI and pending silence checks. Wait for a scheduled retry. Answer a question in its original thread. |
| `deliveries` and `unresolved_writes` | Check the oldest pending operation and its age in seconds. Use `ansi-coworker deliveries` for the whole queue and [recheck a held operation](#recheck-one-operation) only after inspecting its destination. |
| `terminal_failures` and `trace` | Follow the original input, matched reply, queue ID, attempts, terminal event and outbound effects. The trace includes linked worker and result turns. `sent` on an error records delivery of the failure message. |

The command exits with an alert when a runnable delivery is at least one
minute overdue (`delivery_stalled`). Check `deliveries.overdue` for its ID.
For `turn_stalled`, inspect `stalled` for each request and its last progress.
The threshold is one minute for queued work and fifteen minutes for a
running attempt. A scheduled retry gets the full minute after it becomes
due. Human waits have no time limit. These alerts never cancel work or
resend a request.

Summary lists show up to 25 entries. Use the exact delivery ID for a
specific request. For a terminal model failure, repair the model or
runtime first. Review any existing changes and then reply in the same
thread. A delivery retry can recover a saved effect. It never starts a
new model turn.

### Alert the operator

Run `ansi-coworker health` from the host’s service monitor after startup
and on its regular checks. Route exit code **1** and the `alerts` list
to the operator independently of Linear. Exit code **0** means the
check found no active alerts. Already reported failures remain available
for diagnosis. A bad command or unknown delivery ID exits with **2**.

- If the listener never started, check `(cd live && ansi plugins list)`,
  the workspace path and the runtime service log. Restart the listener
  through `ansi runtime serve` with the original profile and store.
- For `access_revoked`, restore the app's team grant and authorize it
  again. The access field reflects the last known grant. There is no
  scheduled permission probe.
- For `delivery_retrying`, inspect the saved operation and restore API
  access. A queued error survives a receiver restart. For `delivery_held`,
  verify the external outcome before acting. Avoid resubmitting the
  original request to get a missing reply.
- A stopped receiver cannot acknowledge new webhooks. After restoring
  it, check provider delivery history for events that exhausted retries.
  The local queue can recover only requests the host accepted. Follow the
  [missed delivery procedure](deployment.md#recover-one-missed-delivery)
  before requesting a fresh prompt.

### Find a blocked reply

Use the host account with `ANSI_LINEAR_STATE_DIR` set. These commands
work offline without loading the app credentials.

```sh
ansi-coworker deliveries
ansi-coworker deliveries "$operation_id"
```

Copy the exact `id` from the first command into `operation_id`. The output
includes the operation, issue and thread IDs, delegation generation, retry
count, Unix timestamps and a short reason. Message text, tokens and
private asset links stay out of the report.

| Status | What to do |
| --- | --- |
| `queued` | Allow the receiver to run. Check `due` and earlier operations in the same thread. |
| `unconfirmed` | A write might be in flight. Let the receiver check Linear on its next attempt. |
| `held` | Inspect the external object and the reason. The thread cannot start another worker or send a later reply. |
| `inactive` | The destination is no longer eligible. An old generation cannot be retried. |
| `finished` | The host recorded the disposition. For an activity, compare `activity` with the ID in Linear. |

### Recheck one operation

After restoring visibility or resolving the discrepancy in Linear, run

```sh
ansi-coworker deliveries "$operation_id" --retry
```

This wakes the writer for a held operation. It preserves any evidence of
a previous send. The receiver checks the same activity UUID, app author,
thread, content and signal. It checks status and label changes against
the saved edit. A conflicting Work log replacement stays intact and the
handoff goes to the thread. A retry never republishes the original prompt.

**Only for an activity reported as `activity not found`**, independently
verify that the app can see the right session and that the activity
was never accepted. A missing result alone can mean delayed visibility
or lost access. If absence is certain, allow another send with the
original UUID.

```sh
ansi-coworker deliveries "$operation_id" --confirm-absent
```

Leave it held if unsure. Repeating an accepted write can create a
duplicate. The receiver makes no exactly-once guarantee across services.
Use Linear’s Stop control to withdraw work that should no longer run.

### Trace delivery

Use `ansi-coworker serve --verbose` to distinguish a local retry deadline,
an activity lookup and an on-demand OAuth refresh. A rate limit delays
the affected thread. The receiver respects Linear’s retry and reset
hints, including GraphQL errors on HTTP 200, and adds randomized backoff
up to 60 seconds when no longer delay is required. Later edits to the
same issue wait in order. Other issues can proceed. When idle, both
processes wait for notifications. There is no periodic Linear query.

From `$ANSI_LINEAR_WORKSPACE`, use `ansi ls` to check the session IDs and
`ansi events trace EVENT_ID` to inspect a particular turn locally.
On v0.10.0 a `liaison.update` consumed by the external listener has no
second agent subscriber. The runtime can record it as `unhandled` and show
a failed session in `ansi ls` even after a successful response. Check
the committed update and returned Linear activity ID before retrying.
Avoid sharing raw journal entries.

- On token expiry the single writer refreshes and replaces the token pair
  together. After revocation, expired refresh credentials or removal of
  team access, restore access and run `authorize` again. Stopped threads
  stay stopped. Use a fresh state directory and dedicated runtime for a
  different installation.
- To disconnect, stop both processes. With the receiver variables loaded,
  run `ansi-coworker uninstall` to revoke the current refresh token and
  disable local delivery. Remove the app in Linear's integrations settings
  and run `(cd live && ansi plugins remove liaison-listener)` in the dedicated profile.
  For Linear reads, run `(cd live && ansi plugins remove linear-reads)`.
  To forget the dedicated reader account as well, run
  `ansi plugins disconnect mcp.linear.app` in the dedicated profile.
  This affects other plugins using that account.
  If you connected GitHub, also run `(cd live && ansi plugins remove github-reads)`,
  revoke the GitHub credential, unset `GITHUB_PERSONAL_ACCESS_TOKEN` and
  remove any private token file.
  Private history remains on the host.

See [verification notes](verification.md) for a reproducible trace, timing
measurements and remaining checks with a real team.
