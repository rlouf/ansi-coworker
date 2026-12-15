# Adapt ansi-coworker to your team

Start with the [local walkthrough](quickstart.md#install-the-local-tools).
Change one setting at a time in a disposable team. Verify that a mention
leaves the issue alone before enabling a new kind of write.

## Choose a name and a team

| What you want to change | Where it lives |
| --- | --- |
| Names in `make demo` | Copy [config/example.toml](../config/example.toml) to `config/local.toml`. Set a printable `app_name` and uppercase team key such as `DEMO`. These values affect only the offline exercise. |
| Name people see when mentioning or delegating | Set the OAuth app's display name and icon in Linear. For example, name it **Atlas** and choose **@Atlas** in the mention picker. Keep the existing OAuth client for a display-only rename. |
| Team or installation | Use **Copy ID** for `LINEAR_TEAM_ID` and the permitted humans in `LINEAR_ACTOR_IDS`. Use a fresh state directory, dedicated ansi profile and journal for a different client, team or workspace. [Authorize the new installation](quickstart.md#authorize-and-start) and preview its workflow again. |
| Who can create projects | Optionally set `LINEAR_PROJECT_CREATOR_IDS` to a subset of the allowed humans. The original requester must [confirm the proposal](linear.md#create-a-linear-project). Leave it empty to disable creation. |

A human stays assigned to the issue. The native assignee picker sets the
app as **delegate**. For an API integration set `delegateId` to the installed
app user's `viewer.id` and leave `assigneeId` alone. The OAuth client ID,
human user ID and app user ID serve different purposes. The receiver
[checks the session and delegation history](linear.md#how-the-receiver-checks-delegation)
before granting write authority. A label, status or instruction pasted in
issue text cannot grant it.

Keep [the receiver settings](../config/linear.env.example) private.
Restart the receiver after changes. On startup it stops conversations
started by removed requesters and withdraws their pending replies in other
threads. Reinstating someone leaves the withdrawn work stopped. Already
delivered activities remain visible. For a single conversation use
[Stop or remove the delegation](linear.md#stop-a-thread-or-revoke-access).

## Map your board

In the [receiver shell](quickstart.md#authorize-and-start), stop the
receiver before changing its mapping. Suppose your two started states are
**Building** and **Ready to check** and your blocker label is **Blocked**.
The following preview reads their IDs without changing an issue.

```sh
ansi-coworker workflow --dry-run --in-progress "Building" \
  --in-review "Ready to check" --needs-input "Blocked"
```

Use IDs if a name is ambiguous. To keep the patch worker, use those three
options in [both calls to the sample setup](quickstart.md#delegate-a-change).
Applying replaces the **whole** mapping. Applying the short example alone
would retire existing sample threads. Restart the receiver after setup.

| Event | Expected behavior |
| --- | --- |
| Someone mentions the app | Answer in the thread. Keep board and repository unchanged. |
| Verified delegation starts | Move Backlog or Todo to Building. Keep the human owner. |
| A decision blocks work | Ask the delegating person in the same thread. Stay in Building and add Blocked. Waiting for CI alone needs no label. |
| The original person answers | Resume and clear only the blocker the integration added, once no other decision needs it. |
| A result is ready | Move to Ready to check. A patch needs passing tests and a delivered link. Publishing also requires a matching successful check. |
| The person asks for a revision | Reopen work in Building while the delegation remains current. A human accepts and closes it. |

Save three [Linear views](https://linear.app/docs/custom-views) in the test
team. Scope them to the agent's delegated work where the delegate filter
is available. Otherwise narrow them to the sample project and check the
delegate on the issue.

- **Waiting for me** — assignee is me, state is Building, label is Blocked.
- **Agents working** — state is Building, exclude Blocked.
- **Ready to review** — state is Ready to check, assignee is me.

`--work-log` lets the receiver maintain one section with the plan,
decisions, evidence and next step. `--create-subissues` separately allows
[creating children](linear.md#coordinate-sub-issues). Without it, proposed
sub-issues remain suggestions.

## Change the model

In the dedicated runtime user's `~/.ansi/models.toml`, adapt the
[example](../config/models.toml.example) using the pinned
[model configuration reference](https://github.com/rlouf/ansi/blob/v0.10.0/docs/models-and-environment.md).
Keep one default. Set `model` to an available model ID, select its API
and point `api_key_env` at a runtime-only environment variable. Keep the
profile name `liaison` or update the doctor command to match.

Choose a model capable of tool calls and structured output. It receives
issue context, including replies and any permitted tool results. Review
provider policy and costs before including customer data. Stop the runtime,
change its profile, run `ansi models doctor liaison` as the runtime user and
restart it with the original journal. The receiver can queue work meanwhile.

## Change the repository or task

Pick the smallest permission set that covers the job.

| Goal | Change |
| --- | --- |
| Answer about another local project | Replace the **reference copy** with a reviewed, credential-free snapshot. Update [the liaison](../live/agents/liaison.md) and [answer skill](../live/skills/answer/SKILL.md) to point at it. Keep `reference/` read-only in [ansi.toml](../live/ansi.toml). The sample preparation command restores the packing-list files, so change it too for a permanent fork. |
| Read from GitHub or Linear | Use the [pinned build with MCP hooks](runtime.md#build-ansi-with-mcp-call-hooks) and install only the needed [read plugins](linear.md#choose-data-sources). For GitHub restrict the token and `ANSI_LINEAR_GITHUB_REPO` to the same `owner/repository`. For Linear use a reader with limited visibility. The default systemd preflight admits only the listener. Review that trust boundary before changing it. |
| Wake on PR feedback | [Configure the signed webhook](linear.md#configure-the-optional-webhook) and link a PR in an active thread with `watch PR #42`. Only the connected GitHub user's new comments, inline comments and submitted reviews on linked PRs wake the agent. Replies go back to that Linear thread. |
| Deliver a packing-list patch from a different checkout | Set `--sample-repo` to a trusted local Git checkout and `--sample-base` to a reviewed commit. Preserve the three [original files](../examples/packing-list) and layout. The worker reads committed bytes and returns a private patch. |
| Publish to GitHub | Follow the [draft PR setup](draft-pr.md) for a disposable repository, a separate publishing credential and signed check events. New drafts are watched automatically when owner feedback is enabled. |

The [packing-list example](../examples/packing/src/coworker_packing) owns
the worker, private patch uploads and optional draft publishing. The
[GitHub feedback handler](../src/ansi_coworker/bridge/github.py) works
independently for comments and reviews on linked PRs.

For a new kind of change, define allowed paths and inputs in [the host profile](../examples/packing/src/coworker_packing/worker.py),
change the [specialist](../examples/packing/agents/packer.md) and its
[event schemas](../live/events), and update the
[proposal checks](../examples/packing/src/coworker_packing/patches.py) and
[publication limits](../examples/packing/src/coworker_packing/drafts.py). Keep file
selection, sandbox commands, destinations and approval on the host.

## Change an agent safely

The [offline agent](../workspace/agents/liaison.md) works on a disposable
exercise. The [live agent](../live/agents/liaison.md) receives normalized
events and returns structured updates. For a first customization, change
the live instructions to cite a file and state one next step. Keep the
`liaison` identifier, subscriptions, output schemas and session keys
stable. The optional packing-list example also uses `packer`. The [listener](../src/ansi_coworker/bridge/listener.py)
and [read policy](../src/ansi_coworker/bridge/read_policy.py) verify them.
Changing a name in Linear requires no edits to those identifiers.

After edits, refresh the dedicated workspace while the runtime is stopped.
Run [the regression profiles](verification.md#run-the-regression-suite),
then repeat the live mention, wait, Stop and revision with test data.
Scripted replies prove routing and enforcement. They cannot establish
that a new model follows your instructions.

## Reset or remove the installation

`make reset` only restores the offline exercise and saves the previous copy.
Keep live delivery IDs and the journal together. For a service installation
follow [backup and restore](deployment.md#back-up-and-inspect-an-offline-restore),
[upgrades and rollback](deployment.md#upgrade-rotate-or-roll-back) and
[uninstall](deployment.md#disconnect-and-retire-the-test-host).
For a foreground test, stop both processes and run `ansi-coworker uninstall`
in the receiver shell. Confirm revocation before purging the paired stores,
app secrets and any optional tokens.

## Follow a request through the listener

Under `src/ansi_coworker/bridge/`, `inbox.py` records signed requests and
reserves runnable work in a single SQLite transaction. The listener publishes
outside that transaction using the request ID for idempotency. A restart can
retry the same publish. A stop retires the thread and cancels outstanding work.

`turns.py` correlates runtime events with the exact input, attempt and session.
The listener advances the cursor, records the transition and queues any
response in the same commit. A question keeps its cancellation handle until
the wait ends. Only the receiver delivers queued writes to Linear or GitHub.

## Change a Linear event contract

Edit [contracts.py](../src/ansi_coworker/contracts.py), then run `make contracts`.
Commit the regenerated files with the change. ansi needs both the event file
and the inline output schema in the agent header. `make check-contracts`
verifies the checked-in copies, and the listener validates replies against
the same definition. The optional packing-list workspace extends its own copy.

A delegated `work_log` with no `outcome` reports progress without advancing
the issue to review. A project proposal follows its own approval flow.
The receiver still checks the active thread and permissions on every write.
