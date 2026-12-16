# From a question to a reviewed patch

For conversations and delegation on an Apple Silicon Mac, use
[interactive setup](setup.md). This guide exercises the Linux patch worker.

Use the [offline demo](../README.md#try-it-offline) if you only have
Python and Make. The local walkthrough below runs the same task through
a real ansi runtime. Stop there for a credential-free test, or continue
to a disposable Linear team. Neither path publishes to GitHub.

## Install the local tools

Start at the root of a fresh [ansi-coworker checkout](../README.md#try-it-offline).
Use a regular user on ARM64 or x86-64 Linux, Python 3.11+, Git, Make,
[uv](https://docs.astral.sh/uv/getting-started/installation/) and the
[ansi v0.11.0 release](https://github.com/rlouf/ansi/releases/tag/v0.11.0).
The patch checks need Debian-style libraries, `/usr/bin/python3`,
util-linux and Bubblewrap with `--disable-userns` and working unprivileged
user namespaces. The [sandbox](../examples/packing/src/coworker_packing/worker.py) refuses
to run proposed code directly on the host.

On Ubuntu 24.04, AppArmor can prevent Bubblewrap from setting up its
private network namespace. If the sandbox probe fails, ask the host
administrator to review Ubuntu's `bwrap-userns-restrict` profile in
`apparmor-profiles`. The [hosted test](../.github/workflows/regression.yml)
loads it on a disposable runner. Keep system-wide restrictions enabled.

Install the matching CLI, runtime and guest together. Use a fresh directory.
Stop if the SHA-256 check fails.

```sh
bin="$HOME/.local/opt/ansi-0.11.0/bin"
mkdir -p "$(dirname "$bin")"
python3 -I src/ansi_coworker/bootstrap.py ansi "$bin"
export PATH="$bin:$PATH"
ansi --version
```

The [installer](../src/ansi_coworker/bootstrap.py) checks SHA-256 before extraction. Expect `ansi 0.11.0`. Fetch the locked dependencies,
including the [pinned Python SDK](../pyproject.toml), then run the test.

```sh
make test-setup
make walkthrough
```

**What you can verify locally** — The mention and follow-up leave the
board and Git tree untouched. The listener saves a question to the journal.
Both processes restart after a human edits the brief. The same decision
arrives three times and the worker runs once. You should see two files in
the [patch summary](../README.md#verify-a-change-locally) and `git apply --check passed`.
Git, the signed HTTP receiver, listener, journal, isolated tests, download
and digest check are real. The model, Linear, OAuth and file service run as
local fixtures. The model stages its wait through the SDK. No VM, provider
keys, real tickets or paid calls are involved. Temporary files disappear
afterward. For a live model without Linear, [run the VM exercise](runtime.md#run-the-task-in-the-vm).

## Connect a test team

For [guided setup](setup.md), run `./ansi-coworker setup` from the checkout.
It can keep the receiver and runtime running in the background. Skip the
manual instructions below if you used the wizard.

Use a **fresh dedicated Linux user** on a persistent host with QEMU,
working KVM, an approved model and a stable public HTTPS hostname.
You need a Linear workspace admin, a test team and one disposable project.
Start from the same checkout and tool installation as above. These are
foreground instructions. For automatic startup after logout or reboot,
use the [systemd installation](deployment.md) with its
[private patch configuration](deployment.md#choose-the-workflow).
Run only one copy against the same databases.

### Prepare the host

Open three Bash terminals at the checkout root. Run this block in **each**
terminal. A runs the receiver, B runs the runtime and C is for inspection.
Only paths are shared between the shells.

```sh
umask 077
export PATH="$PWD/.venv/bin:$HOME/.local/opt/ansi-0.11.0/bin:$PATH"
export ANSI_LINEAR_STATE_DIR="$HOME/.local/state/ansi-coworker"
export ANSI_LINEAR_WORKSPACE="$HOME/.local/share/ansi-coworker/work/live"
```

**A · One-time setup.** Review [the manifest](../plugins/liaison-listener/plugin.yaml)
and [its host command](../src/ansi_coworker/bridge/listener.py) before
installing. The trusted listener can read the shared SQLite store,
including rotating tokens. Keep the receiver's environment, repository
and databases outside the VM mount. Its `work/` parent should contain
only `live/`. Use new paths to avoid overwriting configuration.

```sh
make prepare-live
mkdir -p "$ANSI_LINEAR_STATE_DIR" "$ANSI_LINEAR_WORKSPACE/plugins"
cp -R examples/packing/live/. "$ANSI_LINEAR_WORKSPACE/"
(cd live && ansi plugins install ../plugins/liaison-listener --no-connect)
test -e "$ANSI_LINEAR_STATE_DIR/receiver.env" || install -m 600 config/linear.env.example "$ANSI_LINEAR_STATE_DIR/receiver.env"
```

Expect `installed liaison-listener` in the dedicated profile. No read
plugins are needed. Keep HTTP off in `live/ansi.toml`. The listener uses
a private 9P Unix socket.

### Register the app

In [Linear API settings](https://linear.app/settings/api), open **OAuth
applications** and select or create a private [OAuth app for an agent](https://linear.app/developers/agents).
For a new app, use **ansi** and [the icon](../assets/ansi.png). Replace
`ansi.example.org` with your hostname throughout. The [setup wizard](setup.md#connect-linear)
can prefill these settings for a new app.

| Setting | Value |
| --- | --- |
| Redirect URI | `https://ansi.example.org/oauth/callback` |
| Webhook URL | `https://ansi.example.org/webhooks/linear` |
| **Agent session events** | `AgentSessionEvent.created` starts a mention or delegation. `prompted` carries replies and Stop. |
| **Issues** | `Issue` changes catch closure, removal and delegation changes. |
| **Permission changes** | `PermissionChange` handles loss of team access. |
| **OAuth authorization** (if shown) | The manifest requests `OAuthAuthorization`. Linear sends `OAuthApp` with action `revoked` when access ends. |

Enable webhooks on the OAuth application. Find **Agent session events** at
the bottom of the event list. You can skip workspace webhooks and ordinary
comment events. Use the [Caddy configuration](../deploy/Caddyfile) and
[HTTPS instructions](deployment.md#configure-https-and-authorize) for the
proxy only. Forward just GET `/oauth/callback` and POST `/webhooks/linear`
to `127.0.0.1:8787`. Preserve the signed bytes, `Linear-Signature` and
`Linear-Delivery`. Disable request logs and keep the clock synchronized.
See [Linear's webhook contract](https://linear.app/developers/webhooks).

Privately edit `$ANSI_LINEAR_STATE_DIR/receiver.env` in A. Use the
[template](../config/linear.env.example) and quote values as Bash literals.
Only source a file you control. Never put secrets in issues, shell history,
the checkout or the model environment.

| Key | Where to get it |
| --- | --- |
| `LINEAR_CLIENT_ID` and `LINEAR_CLIENT_SECRET` | Your OAuth application's credentials |
| `LINEAR_WEBHOOK_SECRET` | The application's separate webhook signing secret |
| `LINEAR_REDIRECT_URI` | The exact HTTPS callback registered above |
| `LINEAR_TEAM_ID` | Use **Copy ID** for the test team, not its short key |
| `LINEAR_ACTOR_IDS` | Comma-separated human user UUIDs, starting with your own |

Leave project creation and GitHub fields empty. The app can deliver a
patch to an existing project without permission to create new projects.

### Authorize and start

**A · Receiver.** Generate a one-use link and start the callback server.
Wait for the listening message before opening the link privately as an
admin. Grant access only to the test team.

```sh
set -a
. "$ANSI_LINEAR_STATE_DIR/receiver.env"
set +a
ansi-coworker authorize
ansi-coworker serve --port 8787
```

The [OAuth flow](https://linear.app/developers/oauth-2-0-authentication)
uses `actor=app`, PKCE and a ten-minute state. It requests
`read,write,app:assignable,app:mentionable` for identity and access checks,
activities and permitted writes, delegation and mentions. The write scope
is broad. The host checks authority again for each operation. Expect
`Installed. You can close this tab.` A new link invalidates the old one.

**B · Runtime.** Install a fresh [model profile](../config/models.toml.example)
and prepare the [verified Linux boot files](runtime.md#linux-guest-boot)
once. Adapt the model ID to one available to your account.

```sh
mkdir -p "$HOME/.ansi"
test -e "$HOME/.ansi/models.toml" || install -m 600 config/models.toml.example "$HOME/.ansi/models.toml"
python3 -I src/ansi_coworker/bootstrap.py boot "$HOME/.local/share/ansi-coworker/boot-v0.11.0"
```

Have your secret manager supply `ANTHROPIC_API_KEY` **only to B** for
this example, or [choose another provider](adapt.md#change-the-model).
The probe makes a small billable request. Run the following in B.
Check for a ready model and the installed listener before proceeding.

```sh
export MINIMAL_VM_KERNEL="$HOME/.local/share/ansi-coworker/boot-v0.11.0/vmlinuz"
export MINIMAL_VM_INITRD="$HOME/.local/share/ansi-coworker/boot-v0.11.0/initramfs.cpio.gz"
cd "$ANSI_LINEAR_WORKSPACE"
export ANSI_SHELL_WORKSPACE_ROOT="$(dirname "$PWD")"
ansi doctor &&
ansi models doctor liaison &&
ansi runtime serve
```

Expect `Runtime is running.` In **C**, run `ansi-coworker health`.
Look for `access` set to `enabled`, a `connected` listener and no alerts.
The report reads only local state and the runtime socket.

### Ask without changing the issue

On a disposable Todo issue, choose the app from the mention menu.

> **@ansi** What does packlist print with no arguments? Cite the file.

Expect an acknowledgement and one response in that thread. The answer
should explain that the loop in `packlist.py` prints nothing. Reply
**Does that include a newline?** without another mention. It doesn't.
Verify that status, assignee, labels, description and files stayed the
same. Only agent activities should have been posted.

### Delegate a change

Make sure your team has two distinct **started** statuses and an ordinary
**Needs input** label. Create the label manually or omit `--needs-input`.
Choose an empty test project owned by this team. All verified delegations
there will follow the sample task. In **A**, stop the receiver with Ctrl-C.
Replace the placeholder with the project's **Copy ID** value.

```sh
project=REPLACE_WITH_PROJECT_UUID
base=$(git rev-parse HEAD)
configure_packing_list() {
  ansi-coworker workflow "$1" --in-progress "In Progress" --in-review "In Review" \
    --needs-input "Needs input" --work-log --sample-project "$project" \
    --sample-repo "$PWD" --sample-base "$base"
}
configure_packing_list --dry-run
```

Check the team, project, commit and resolved IDs. A shortened preview
with synthetic IDs looks like this.

```text
In progress In Progress (active)
In review In Review (verify)
Needs input Needs input (input)
Work log enabled
Sub-issues propose only
Dry run. No workflow settings or issues changed.
```

Applying replaces the previous mapping. It permits delegated status and
label changes, a managed Work log in the description and private Linear
patch uploads in the selected project. It does not enable sub-issue
creation, GitHub pushes or automatic completion.

```sh
configure_packing_list --apply
ansi-coworker serve --port 8787
```

1. Create a Todo issue in that project. Use **Add JSON export to the
   packing list** and the brief below. Assign it to yourself.
   Open **Assignee** and select
   **ansi** as the delegate. Verify that the human stays assigned.

   > Add a leading `--json` flag to packlist.py. Preserve text output,
   > order and duplicates. Ask me about empty input before editing.
   > Send a tested patch here for review.

2. Look for **In Progress**, the **Needs input** label, a Work log and a
   question about `[]` versus empty output. In C, check `ansi-coworker health`
   for a parked wait. In B, stop with Ctrl-C and run `ansi runtime serve`
   again in the same directory. Keep the same home and state.
3. Reply **Use `[]` and cover Unicode, including café and 帽子** as the
   delegating person in the original agent thread. The label should clear
   if ansi added it. The worker tests the change in isolation.
4. Expect **Download the patch** and **In Review** after successful
   delivery. Verify the decision, base commit and test evidence in Linear.
   Download `packing-list.patch` as a signed-in reviewer into a clean
   checkout at that exact commit.

```sh
sha256sum packing-list.patch
git apply --stat packing-list.patch
git apply --check packing-list.patch
```

Compare the digest to the reply. A successful `--check` is silent. Review
`packlist.py` and `test_json.py` before running any proposed code yourself.
Request a revision in the same thread, or accept the patch and close the
issue yourself. Each revision replaces the prior patch against the same base.

### Stop or investigate

Use **Stop** in the agent session to cancel that thread. Typing “stop”
is ordinary text. Remove the delegation to withdraw authority. See
[what cancellation covers](linear.md#stop-a-thread-or-revoke-access).

For a missing or failed answer, run these in **C**. Replace the placeholder
with the exact `Linear-Delivery` from the webhook record.

```sh
ansi-coworker health
linear_delivery_id=REPLACE_WITH_DELIVERY_ID
ansi-coworker health --delivery "$linear_delivery_id"
ansi-coworker deliveries
```

Inspect `terminal_failures`, `incomplete` and `unresolved_writes`.
A stopped listener needs the original runtime restarted. A held write
needs [reconciliation](linear.md#recheck-one-operation) before any retry.
If the receiver was unreachable, [check the provider's delivery history](deployment.md#recover-one-missed-delivery).
Do not replay old signed bodies or run an issue scanner.

To finish, stop both foreground processes. Run `ansi-coworker uninstall`
in A with its original environment to revoke the app. Confirm removal in
Linear before retiring the private profile. For ongoing use, [adapt the
workflow](adapt.md), [plan backups](deployment.md#back-up-and-inspect-an-offline-restore)
or [enable optional publishing](draft-pr.md).
