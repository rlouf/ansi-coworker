<img src="assets/ansi.png" alt="ansi" width="72" align="right">

# ansi-linear

Ask [ansi](https://github.com/rlouf/ansi) a question in a Linear issue,
then follow up in the same thread. The example uses a tiny packing-list CLI
so you can verify the answer yourself.

| Try it | What happens |
| --- | --- |
| [Connect a test team](docs/linear.md) | Install an app with its own icon and identity. Signed webhooks wake ansi. The agent answers in the original thread with read-only access to the sample. |
| [Keep it running on Linux](docs/deployment.md) | Install the receiver and runtime as independent services behind HTTPS. Check readiness, recover missed deliveries and rehearse a restore with delivery disabled. |
| [Delegate a question](docs/linear.md#enable-delegated-board-updates) | Preview your team's workflow and opt in. Picking ansi as delegate can move work to In Progress and return an answer for review. A separate mention leaves the board alone. |
| [Answer later](docs/linear.md#answer-a-question-after-a-restart) | Delegate the JSON export brief, let ansi ask about empty output, restart it and reply in the original thread without another mention. |
| [Review a tested patch](docs/linear.md#deliver-a-tested-patch) | Enable one disposable project. A specialist implements JSON export, the host checks it in isolation and ansi returns a private patch in the same thread. Ask for revisions there. |
| [Review a draft PR](docs/draft-pr.md) | Opt the sample project into GitHub publishing. Follow the draft and CI result in Linear. A revision updates the same PR and waits for its own check. |
| [Keep a Work log](docs/linear.md#keep-a-work-log) | Track the plan, decisions, evidence and next step in one section. Review proposed sub-issues or let ansi create them and report their status on the parent. |
| [Stop a thread](docs/linear.md#stop-a-thread-or-revoke-access) | Use Linear’s Stop button to cancel a turn or an unanswered question. Other conversations can continue. Closing the issue stops all its threads. |
| [Recover an interrupted reply](docs/linear.md#inspect-and-recover) | Run `ansi-linear deliveries` on the host. Inspect an uncertain write and recheck that operation without asking the agent to repeat the work. |
| [Find out why ansi is quiet](docs/linear.md#check-a-quiet-thread) | Run `ansi-linear health` to see waits, retries and failed turns. Trace a signed webhook through to the activity in Linear. |
| [Connect Linear reads](docs/linear.md#connect-linear-reads) | Look up issues, comments, projects, teams and documents through this repository’s [read-only plugin](plugins/linear-reads/plugin.yaml) and Linear’s hosted MCP server. |
| [Connect GitHub](docs/linear.md#connect-github) | Inspect one repository through [github-reads](plugins/github-reads/plugin.yaml) and GitHub’s official MCP server. Requires a read token. |
| [Watch a pull request](docs/linear.md#watch-a-pull-request) | Reply `watch PR #42` in a Linear agent thread. The connected GitHub user's comments, inline comments and submitted reviews wake ansi. Summaries go back to that thread. |
| [Create a Linear project](docs/linear.md#create-a-linear-project) | Ask ansi to draft a project, review the name and overview, then choose **Create project** in the thread. |
| [Run the regression suite](docs/verification.md#run-the-regression-suite) | Run `make test-setup` once, then `make test-offline` without an app or credentials. Add `make test-runtime` or `make test-vm` to exercise ansi v0.10.0. |
| [Try it offline](#try-it-offline) | Simulate a question, a delegated change and a later reply using just Python and Make. |

Signed webhooks wake ansi. [liaison-listener](plugins/liaison-listener/plugin.yaml)
routes the conversation and the receiver sends replies as the Linear app.
Board updates are off by default. When enabled, the receiver verifies
the delegation before changing a status or a configured blocker label.
Description edits and sub-issue creation each have their own opt-in.
The optional worker only handles the packing-list sample. It runs checks
in Linux Bubblewrap. Private Linear patches need no GitHub token.
Draft PRs require an explicit repository mapping and a separate receiver token.
The human keeps ownership and decides when the issue is done.
Both [MCP connections](docs/linear.md#choose-data-sources)
are optional and read-only. Only the receiver can create a project after
the requester approves the draft. The offline exercise runs in a separate
workspace and never connects to Linear.

For either MCP plugin and the full `make test-live` suite, [build the pinned ansi revision](docs/runtime.md#build-ansi-with-mcp-call-hooks).
It includes [ansi PR #62](https://github.com/rlouf/ansi/pull/62). The
published v0.10.0 release works for routing, runtime, guest and draft PR checks.
Upgrading an existing checkout? Follow the [plugin rename steps](docs/linear.md#upgrade-an-existing-installation)
before restarting the runtime.

## Try it offline

With Python 3.11+ and Make, run the following from the checkout.

```sh
git clone https://github.com/rlouf/ansi-linear.git
cd ansi-linear
make demo
make test
```

The demo uses only the Python standard library. It generates an in-memory
signing key, signs the sample events and runs a scripted worker. The
transcript includes this decision.

> **You** — Add --json to the packing list. Preserve the existing text output.
>
> **ansi** — Should an empty JSON list print [] or nothing? I recommend [].
>
> **You** — Print [] for an empty JSON list. Include a Unicode regression test.

Compare the two snapshots of the issue. The same Work log picks up the
decision, names the existing Unicode test and records which tests to add
next. The discussion link is synthetic. The replay leaves implementation
for you or your agent. `make test` runs the fixture suite and the original
CLI's regression tests without installing anything.

## Run the exercise

```sh
make reset
python3 workspace/packing-list/packlist.py jacket "spare socks" café
```

```text
- jacket
- spare socks
- café
```

Read [the task](examples/packing-list/TASK.md) and work in the ignored
`workspace/packing-list/` directory. Each reset backs up the previous copy
under `.state/previous-*/` and restores the [original files](examples/packing-list).
Only reset between runs. This leaves the ansi journal intact.

| Command | What it exercises | Additional requirements |
| --- | --- | --- |
| `make check` | Load the agent, skill and three JSON schemas. Show the event graph. | ansi v0.10.0 |
| `make routing` | Publish through the real Python SDK. Verify duplicate suppression and separate issue sessions. | ansi v0.10.0, Git and uv |
| [Run the agent](docs/runtime.md) | Ask, delegate, wait, reply and inspect the resulting code and tests. | A supported VM host and a configured model |

## Adapt the offline exercise

Copy [config/example.toml](config/example.toml) to `config/local.toml` to
change the display name and team. The local configuration accepts exactly
two strings, `app_name` (nonempty printable name) and `team` (uppercase key
such as `DEMO`). Keep them stable throughout a run.

The [host package](src/ansi_linear) generates the events. The
[liaison](workspace/agents/liaison.md) receives `linear.request` and
`linear.reply`, then emits `liaison.update`. The [skill](workspace/skills/linear/SKILL.md)
describes how to ask and wait in a particular thread. The [event schemas](workspace/events)
define the normalized payloads. The [live workspace](live) uses
its own schemas and a [trusted host listener](plugins/liaison-listener).

Licensed under [Apache 2.0](LICENSE).
