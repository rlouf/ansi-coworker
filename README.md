<img src="assets/ansi.png" alt="ansi" width="72" align="right">

# ansi-linear

Mention **@ansi** on a Linear issue for an answer in the thread. To hand
over a task, open **Assignee** and pick **ansi** as the delegate. You stay
the assignee. If ansi asks a question, reply in that thread when you're
ready, even after a restart. You decide when to close the issue.

On a dedicated x86-64 Ubuntu 24.04 host with KVM, Git and Python 3, run
this in a private terminal as a regular user.

```sh
curl -fsSL https://raw.githubusercontent.com/rlouf/ansi-linear/main/install.sh | sh
```

The [installer](install.sh) clones `main` into `~/ansi-linear` and opens
the setup wizard. It leaves existing directories alone. To choose another
location or review the code first, run these commands instead.

```sh
git clone https://github.com/rlouf/ansi-linear.git
cd ansi-linear
./ansi-linear setup
```

Bring a model API key and Linear workspace admin access. The
[wizard](docs/setup.md) offers a temporary Cloudflare tunnel for testing
or your existing HTTPS hostname. It guides app registration, starts the
agent and checks your first conversation. See [the offline demo](#try-it-offline)
for a walkthrough without accounts or KVM.

Here’s a shortened conversation from the local packing-list example.
Names, links and IDs are omitted.

> **You** · @ansi What does packlist print with no arguments?
>
> **ansi** · Nothing. The loop in `packlist.py` prints one line per item.
>
> **You delegated** · Add `--json`. Preserve the existing text output.
>
> **ansi** · Should an empty list print `[]` or nothing? I recommend `[]` so clients can parse valid JSON.
>
> **You replied later** · Use `[]` and cover Unicode.
>
> **ansi** · Tests passed. The patch is ready for review.

## How it wakes up

```mermaid
flowchart LR
    L[Linear thread] -->|Signed webhook over HTTPS| R[Receiver and delivery worker]
    R -->|Activities, approved updates and patch| L
    subgraph Host [Your Linux host]
        R <-->|Requests and receipts| D[(Private SQLite store)]
        D <-->|Turns and results| A[ansi runtime and listener]
        A <-->|Waits and replies| J[(ansi journal)]
    end
```

The receiver saves each request before acknowledging it. It can accept
work while [ansi](https://github.com/rlouf/ansi/releases/tag/v0.10.0)
is down. The listener drains pending work when the runtime returns.
A parked question uses no worker slot. Neither process polls Linear for
issues. Only the receiver writes to Linear.

## Choose a starting point

| Path | What you need | What runs and what it costs |
| --- | --- | --- |
| [Replay the conversation](#try-it-offline) | Git, Make, Python 3.11+ | Scripted events and replies. No accounts, network after cloning or API fees. |
| [Run real ansi locally](#verify-a-change-locally) | Linux, uv, ansi v0.10.0, Git and Bubblewrap | A real restart, tests and a reviewable diff with a scripted model and local APIs. No keys or provider charges. |
| [Connect a Linear test team](#set-up-the-host) | Linear admin access, a model and a persistent Linux host with KVM | Real replies and optional private patches. Budget for hosting, model usage and your Linear plan. No GitHub integration required. |
| [Publish a draft PR](docs/draft-pr.md) | The connected installation, a disposable GitHub repository, publishing credential and signed check webhook | Creates branches and draft PRs. GitHub Actions minutes and storage may cost extra. Merging stays with you. |

## Set up the host

After a curl install, run `cd ~/ansi-linear` first.
Run `./ansi-linear setup` again to resume. Use `./ansi-linear status`
to check the receiver and listener, `./ansi-linear configure` to edit
one setting and `./ansi-linear stop` to stop the processes the wizard
started. Stopping a temporary tunnel expires its URL. See the
[setup guide](docs/setup.md) for restart instructions, unattended TOML
configuration and the [systemd deployment](docs/deployment.md) for reboot recovery.

## Try it offline

```sh
git clone https://github.com/rlouf/ansi-linear.git
cd ansi-linear
make demo
make test
```

The demo signs synthetic events in memory. Look for `Waiting for input`
and the updated **Decisions** in the second Work log. This replay ends
before implementation. It sends no messages and edits no files.

To inspect the original program, run these commands from the checkout.

```sh
make reset
python3 workspace/packing-list/packlist.py jacket "spare socks" café
```

Expect three lines beginning with `- `. With no arguments the program prints
nothing. Reset backs up an earlier exercise under `.state/previous-*/`.
It leaves the live installation alone.

## Verify a change locally

[Install the pinned tools](docs/quickstart.md#install-the-local-tools), then run

```sh
make test-setup
make walkthrough
```

The [walkthrough](tests/live/walkthrough.py) verifies the answer leaves
the board and repository alone. It restarts both processes while the
delegation is waiting, preserves a human edit and replays the decision
twice. It resumes the same thread once, runs the proposed tests
in a sandbox and checks the downloaded patch in a disposable Git checkout.
The final lines include

```text
Checked  Tests passed. One private patch. Ready for human review.
 examples/packing-list/packlist.py  |    4 ++++
 examples/packing-list/test_json.py |   11 +++++++++++
 2 files changed, 15 insertions(+)
Checked  The patch digest matches and git apply --check passed.
```

The [live quickstart](docs/quickstart.md#connect-a-test-team) walks through
your first real mention and delegation. Board changes, the Work log and
patch uploads require explicit setup.

## Go further

- [Use your own model, team, workflow, repository and agents](docs/adapt.md).
- [Run a real model in a VM without Linear](docs/runtime.md#run-the-task-in-the-vm).
- [Keep the services running and recover after an outage](docs/deployment.md).
- [Inspect a failed turn](docs/linear.md#check-a-quiet-thread), [recover a reply](docs/linear.md#find-a-blocked-reply) or [stop work](docs/linear.md#stop-a-thread-or-revoke-access).
- [Enable optional reads](docs/linear.md#choose-data-sources), [follow reviews on a linked PR](docs/linear.md#watch-a-pull-request) or [approve a new project](docs/linear.md#create-a-linear-project).
- [Run the regression suite and see what still needs a live check](docs/verification.md).
- [Read the release report, compatibility table and known limitations](docs/release.md).

Licensed under [Apache 2.0](LICENSE).
