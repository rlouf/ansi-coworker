<img src="assets/ansi.png" alt="ansi" width="72" align="right">

# ansi-coworker

**An asynchronous AI coworker for Linear and GitHub, powered by [ansi](https://github.com/rlouf/ansi).**

Mention **@ansi** on a Linear issue for an answer in the thread. To hand
over a task, open **Assignee** and pick **ansi** as the delegate. You stay
the assignee. If ansi asks a question, reply in that thread when you're
ready, even after a restart. With [GitHub connected](docs/linear.md#watch-a-pull-request),
your comments and reviews on a linked pull request wake the same thread.
On drafts ansi opened through the GitHub App, ask for a change directly
on the PR. ansi tests the change, pushes a commit to the same branch and
reports back in Linear. You decide when to merge and close the issue.

## Interactive setup

Run as a regular user with Linear workspace admin access and either a
Codex subscription or a model API key. Coworker includes its own Python,
ansi runtime and Linux guest helper. You can start it from any directory.

**Apple Silicon Mac with macOS 13+**

```sh
brew install rlouf/tap/ansi-coworker
ansi-coworker
```

**Ubuntu 24.04 with KVM on ARM64 or x86-64**

```sh
curl -fsSL https://github.com/rlouf/ansi-coworker/releases/latest/download/install.sh | sh
```

The [installer](install.sh) verifies the archive, links
`~/.local/bin/ansi-coworker` and starts the [wizard](docs/setup.md).
For existing installations, [stop and upgrade](docs/setup.md#switch-launchers-or-upgrade)
using the same account.

On a Linux server such as a DGX Spark, choose [**Always on**](docs/setup.md#linux-startup)
at the first prompt. Coworker starts at boot, stays up after SSH disconnects
and recovers from crashes. Use Tailscale Funnel or a stable HTTPS hostname.
Press Enter for **On demand**, the default for trying Coworker.

1. **Check the host and choose a model.** The wizard checks virtualization and asks
   before installing missing tools. Keep your existing ansi model or choose
   Anthropic, OpenAI, Codex Subscription or an OpenAI-compatible endpoint.
   For Codex, sign in with ChatGPT on the host as the user running setup.
   Over SSH, run `codex login --device-auth` first. The optional model check
   uses subscription quota or API credits.
2. **Choose how Linear reaches ansi.** Select [Tailscale Funnel](docs/setup.md#tailscale-funnel)
   for a stable public `ts.net` URL without buying a domain. Setup recommends
   Funnel when it detects a usable installation and asks before publishing.
   In On demand mode you can also try a temporary Cloudflare tunnel without
   an account or bring your own HTTPS hostname. On a Mac, Funnel requires
   open-source `tailscaled` for Unix socket forwarding.
3. **Connect Linear.** [Use an existing OAuth app or create one](docs/setup.md#connect-linear).
   For a new app, the wizard prefills both URLs and the webhook events.
   Review and save the app in Linear, then enter its client ID, client secret
   and webhook signing secret in the terminal. Open the
   private authorization link in your browser. Back in the terminal, select
   your team and the people allowed to use ansi **by name**. Include yourself.
   Review your choices and approve background startup.
4. **Try a conversation.** Open a test issue before starting the optional
   check. Start a new comment, select **@ansi** from the mention menu and
   paste the question and code from the terminal after it. Send the comment.
   Reply to ansi in the same thread with the second prompt. The wizard
   checks that both answers reached Linear.

5. **Connect GitHub (optional).** Run [`ansi-coworker setup --github`](docs/setup.md#connect-github)
   to jump here if Linear is already connected. Choose **Register a GitHub App
   in your browser**. Review the prefilled permissions, install the app on
   the repositories you choose and press Enter. Setup saves the key, discovers
   the installation and configures signed PR feedback by default. The agent
   can clone those repositories, edit and test code in its microVM, and open
   draft PRs. A personal token also works for single-repository reads.

Try a small task in Linear. Select **@ansi** from the mention menu and
replace the repository names with yours.

> @ansi Open a PR in owner/client to update the example for the new API in owner/server. Run the relevant tests and report the results.

If ansi needs a destination, reply `/pr owner/client` followed by the task.
Once the draft is up, try leaving an inline comment like **Please add a test
for an empty response.** No mention is needed. The [GitHub guide](docs/setup.md#review-a-draft)
explains who can request edits and when ansi will stop.

To pause, press Ctrl-C. To resume, run `ansi-coworker`.
Once connected, the same command shows your installation. Use it to change
who can ask for work, check connections, repair a route or repeat the test.
Type `?` at a **Help me choose** menu for advice. Use `ansi-coworker setup --help` to see all setup options.
Already running ansi-linear? [Upgrade your existing installation](docs/setup.md#upgrade-from-ansi-linear).
You can also [try the offline demo](#try-it-offline) without accounts or a VM.

## Example conversation

The [optional example](examples/packing) adds a packing-list CLI and a
specialist to demonstrate the
[tested patch workflow](docs/linear.md#deliver-a-tested-patch).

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
    subgraph Host [Your Mac or Linux host]
        R <-->|Requests and receipts| D[(Private SQLite store)]
        D <-->|Turns and results| A[ansi runtime and listener]
        A <-->|Waits and replies| J[(ansi journal)]
    end
```

The receiver saves each request before acknowledging it. It can accept
work while [ansi](https://github.com/rlouf/ansi/releases/tag/v0.11.0)
is down. The listener drains pending work when the runtime returns.
A parked question uses no worker slot. Neither process polls Linear for
issues. Only the receiver writes to Linear.

## Choose a starting point

| Path | What you need | What runs and what it costs |
| --- | --- | --- |
| [Replay the conversation](#try-it-offline) | Git, Make, Python 3.11+ | Scripted events and replies. No accounts, network after cloning or API fees. |
| [Run real ansi locally](#verify-a-change-locally) | Linux, uv, ansi v0.11.0, Git and Bubblewrap | A real restart, tests and a reviewable diff with a scripted model and local APIs. No keys or provider charges. |
| [Connect a Linear test team](#interactive-setup) | Linear admin access, a model and an awake Apple Silicon Mac or Linux host | Real replies on either platform. Optional private patches on Linux. No GitHub integration required. |
| [Publish a draft PR](docs/draft-pr.md) | The connected installation, a disposable GitHub repository, publishing credential and signed check webhook | Creates branches and draft PRs. GitHub Actions minutes and storage may cost extra. Merging stays with you. |

## Manage the agent

Run these commands as the user who ran setup.

| Command | What it does |
| --- | --- |
| `ansi-coworker status` | Check the receiver, listener and recent activity. |
| `ansi-coworker configure` | Change a setting, such as who can ask ansi to work. |
| `ansi-coworker stop` | Stop the agent and any temporary tunnel. |
| `ansi-coworker uninstall` | Stop the agent and revoke Linear access. [Keep local files and history](docs/setup.md#disconnect-linear). |
| `ansi-coworker start` | Restart the agent if its public URL is still valid. |

Tailscale keeps Funnel configured when the agent stops. You can restart
with the same URL. Stopping a temporary Cloudflare tunnel expires its URL.
Run `ansi-coworker setup` to get a new one and update both URLs in Linear. See the
[setup guide](docs/setup.md) for unattended configuration and the
[systemd deployment](docs/deployment.md) for a dedicated service account and host hardening.

## Try it offline

For the offline demo, skip the installer and use a local checkout.

```sh
git clone https://github.com/rlouf/ansi-coworker.git
cd ansi-coworker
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
