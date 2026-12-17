# Set up ansi-coworker

Start with a dedicated, non-root account and outbound
internet access. You need a Linear workspace admin, a test team and a model
account. SSH works. You can approve Linear in a browser on another computer.

* **Mac** — Use macOS 13 or later on Apple Silicon. In Terminal,
  `uname -m` should print `arm64`. Run natively outside Rosetta. The
  wizard offers to install `vfkit` if Homebrew is available. You can
  also run `brew install vfkit` or set `ANSI_VFKIT` to its absolute path.
  Keep the Mac awake to receive webhooks. The [sample patch worker](quickstart.md)
  and systemd services require Linux. You can test conversations and delegation
  on the Mac.
* **Linux** — Use ARM64 or x86-64 Ubuntu 24.04 with QEMU and working KVM. Check that
  the host exposes `/dev/kvm` before renting a VM. Some providers disable
  nested virtualization.

## Install and start the wizard

Use a private terminal. For a remote command, allocate a terminal with
`ssh -t`. All three packages include Python, all runtime dependencies and a
private copy of ansi 0.11.0 with its matching runtime and guest helper.
Your shell's existing `ansi` command stays independent.

**Apple Silicon macOS** — Use the full formula name for the first install.
Homebrew adds the tap and installs vfkit. The short form
`brew install ansi-coworker` requires both the tap and trust for the formula.

```sh
brew install rlouf/tap/ansi-coworker
ansi-coworker
```

**ARM64 or x86-64 Ubuntu** — Run the [installer](../install.sh) with curl and tar.

```sh
curl -fsSL https://github.com/rlouf/ansi-coworker/releases/latest/download/install.sh | sh
```

The installer verifies the SHA-256 checksum before extracting a versioned
directory under `~/.local/opt/ansi-coworker/releases`. It links
`~/.local/bin/ansi-coworker` and starts setup. It leaves shell profiles and
existing checkouts alone. If needed, add `export PATH="$HOME/.local/bin:$PATH"`
to your shell profile. For an unattended install, end the pipeline with
`sh -s -- --no-setup`.

For a manual install, download the [release](https://github.com/rlouf/ansi-coworker/releases/latest)
archive and its matching `.sha256` file. Verify it with `shasum -a 256 -c FILE.sha256`
and extract it. Run `bin/ansi-coworker` inside the extracted folder.
Keep the folder together while services use it.

## Linux startup

On a systemd host the first question is **Startup**. Press Enter for
**On demand**. The agent runs in the background once connected. Run
`ansi-coworker start` after reboot. Some hosts also stop these processes
at logout. Choose this mode to try a temporary Cloudflare Quick Tunnel.

On a DGX Spark, sign in over SSH as a regular user. Check that `uname -m`
prints `aarch64` and `test -c /dev/kvm && echo "KVM present"` succeeds.
Use the Linux installer above. It selects the native archive. Setup offers
`qemu-system-arm` and `ipxe-qemu` on ARM64 or `qemu-system-x86` on x86-64. If you just
joined the kvm group, reboot to refresh the systemd user manager's groups.

Choose **2 · Always on** to start at boot and restart after a crash. Use
[Tailscale Funnel](#tailscale-funnel) or a stable HTTPS proxy that also
starts at boot. Quick Tunnel URLs change on restart. Save model credentials
through setup so they are available without your SSH shell. Once Linear
is connected and the listener is ready, setup enables two systemd user
services. It enables login lingering for your account so **all** your user
services can run while you are logged out. If local policy requires an
administrator, run `sudo loginctl enable-linger "$USER"` and retry.

For an existing installation, run `ansi-coworker setup` and choose
**Startup**. Let active work finish first. To switch from a Quick Tunnel,
stop it, change the public endpoint and update both URLs in Linear first.
To check the services after reconnecting over SSH, run

```sh
ansi-coworker status
ansi-coworker doctor --only services --only https
systemctl --user status ansi-coworker@receiver ansi-coworker@runtime
```

`ansi-coworker stop` stops both services until you run `start` or reboot.
To turn off boot startup, choose **Startup** again. This stops both services
and removes `~/.config/systemd/user/ansi-coworker@.service`. Run
`ansi-coworker start` to continue on demand. Uninstall also removes the
units. Both actions leave login lingering alone because other services may
use it. If none do, you can run `loginctl disable-linger`.

The installer keeps the command path stable across upgrades. If you move
an extracted archive or switch launchers, turn off Always on first and
enable it again from the new launcher. The [machine-wide deployment](deployment.md)
uses its own service account and private data. Use one deployment per host.

## Use the installed command

In a terminal, `ansi-coworker` starts the wizard, resumes a paused interview
or opens the existing dashboard. Press Ctrl-C to pause. Type `?` at the
startup, provider, public endpoint or GitHub access menu for advice.
Use `NO_COLOR=1 ansi-coworker` for plain output. With redirected input or
output the bare command prints help. `ansi-coworker setup --help` lists setup
options. Relative paths such as `--config ./setup.toml` start in your current
directory.

Contributors can still clone the repository and run `./ansi-coworker` from
the checkout with Python 3 and Git. Prefix commands in this guide with
`./` when using that launcher. Keep the checkout in place while its services
run. The [systemd deployment](deployment.md) has its own upgrade procedure.

### Switch launchers or upgrade

Use the **same account** to keep your credentials, team, workspace,
journal and pending requests, including [legacy installations](#upgrade-from-ansi-linear).
Keep `bridge.sqlite` and the ansi journal together when moving or restoring
the installation. If `ansi-coworker status` reports a journal mismatch,
[check the original pair](linear.md#inspect-and-recover) before restarting.
Keep these files in place. The command `ansi-coworker uninstall` revokes
Linear access.

1. Let active work finish. Run `ansi-coworker stop` or, for a checkout,
   `./ansi-coworker stop` inside that checkout.
2. Run `brew update` and `brew upgrade rlouf/tap/ansi-coworker` on macOS.
   On Linux, rerun the installer. To switch from a checkout, use the
   first-install command above. If you installed the wheel with uv, remove
   the old command with `uv tool uninstall ansi-coworker` before switching.
3. Run `ansi-coworker` and check your team and people on the dashboard.
   For a stable URL, run `ansi-coworker start` and then
   `ansi-coworker doctor --only services`. Once the listener connects,
   the checkout is no longer needed for these services.

**Stopping a temporary Cloudflare Quick Tunnel expires its URL.** In that
case, open `ansi-coworker` and choose **Renew the tunnel** before starting.
Update the redirect and webhook URLs on the existing Linear app and the
GitHub webhook URL if configured. Keep the existing apps and grants.

## Refresh a workspace after upgrading

New guided installations use the general-purpose liaison. The GitHub App
creates a fresh `work-v3` coding workspace on its first start and leaves
`work-v2` intact outside the new guest mount.

The ordinary Linear workspace belongs to you. Setup preserves your local
edits, including the agent instructions and event schemas. If your old
workspace includes the packing-list agent and you want the new template,
stop the services, move the entire `work` directory aside and choose
**Repair** in setup. For the default paths, run

```sh
ansi-coworker stop
data="$HOME/.local/share/ansi-coworker"
mv "$data/work" "$data/work-before-upgrade-$(date +%Y%m%d%H%M%S)"
ansi-coworker setup
```

Use `~/.local/share/ansi-linear` instead if that is where the original
installation lives. Keep the backup outside the new `work/` mount. Review
and reapply your custom instructions separately. The journal and Linear
authorization live outside this directory.

## Upgrade from ansi-linear

Keep the existing checkout and the same user account. Stop the previous
version before updating so it can finish shutting down with its own tools.
If you cloned the original repository over HTTPS, update its URL first
with `git remote set-url origin https://github.com/rlouf/ansi-coworker.git`.
Keep your own origin if you use a fork.
From the original checkout, run

```sh
./ansi-linear stop
git pull --ff-only
./ansi-coworker setup
```

If you already pulled the update, use `./ansi-coworker stop` instead.
Stopping a temporary tunnel expires its URL. Update both URLs in Linear
when the wizard gives you a new hostname.

The wizard reuses the original `ansi-linear` directories under `~/.local/state`,
`~/.local/share` and `~/.local/opt`. Keep those paths together with the
same ansi journal. If both directory names exist under state or share,
setup stops. Check which installation owns your active database and
workspace before proceeding. Your Linear identity stays **@ansi**.
The old `ansi-linear` executable and policy aliases are retired. Choose
**Repair** in setup to review the listener command update. Setup only
updates an unchanged listener manifest from the old release. Review
custom manifests yourself and switch the executable to `ansi-coworker`.
For manually installed readers, reinstall the appropriate
[Linear and GitHub plugins](linear.md#connect-github) from this checkout
and check their policy commands before restarting.

For manual deployments, keep your existing `ANSI_LINEAR_*` environment
variables and absolute paths. For systemd, follow the
[service upgrade procedure](deployment.md#upgrade-rotate-or-roll-back).

## Check the host

1. **Tools.** The standalone package supplies the host executables.
   On first use, setup downloads and verifies the matching VM boot files.
   Optional GitHub and tunnel tools download when selected. The
   [checkout launcher](../ansi-coworker) can install uv and the paired
   ansi release with your approval. See the [pinned checksums](../src/ansi_coworker/bootstrap.py).
   The wizard checks vfkit on macOS. On Linux it offers to install QEMU
   on apt-based systems and grant the current user KVM access.
2. **Model.** Setup keeps your existing ansi default. On a new profile,
   choose a provider and a model ID available to your account.

   1. **Anthropic (API Key)** uses the Messages API.
   2. **OpenAI (API Key)** uses Chat Completions with separate API billing.
   3. **Codex Subscription** appears when ansi can read a ChatGPT login on
      this host. Run `codex login status` as the user running setup. To sign
      in over SSH, run `codex login --device-auth` and repeat setup. ansi
      reads and refreshes the login in `~/.codex/auth.json` or
      `$CODEX_HOME/auth.json`. A CLI installation alone, an API-key login
      or a login stored only in the system keychain won't enable this option.
   4. **OpenAI-compatible endpoint (API Key)** asks for a base URL such as
      `https://gateway.example.com/v1` or `http://127.0.0.1:8000/v1`.
      You can also paste the full Chat Completions URL. Check the displayed
      destination, enter the server's model ID and supply its own key at the
      hidden prompt. This option uses `OPENAI_COMPATIBLE_API_KEY` separately
      from `OPENAI_API_KEY`. Use HTTPS for remote servers.

   The optional model check and runtime startup can use subscription quota
   or API credits. The provider sees authorized issue content. See
   [other providers](adapt.md#change-the-model) to use a custom profile.
   If `~/.ansi/models.toml` is readable by others, interactive setup can
   offer to set its permissions to `0600` without changing the contents.
   Use `ls -ld ~/.ansi/models.toml` to check the owner, mode and link count
   without printing keys. For a symlink or a file with multiple hard links,
   use a separate regular file owned by your account. The wizard leaves
   linked files alone. Checks and unattended setup never change permissions.
3. **Storage.** Keep at least 1 GiB free and allow room for guest images,
   the journal and backups. Use private directories you own with mode
   `0700`, private files with mode `0600` and no symlinks. Keep only the
   installed `live/` project under the guest mount `work/`.

`ansi-coworker setup --check` inspects prerequisites without installing
host tools, asking for app secrets or making model requests. If the machine cannot run a guest,
try `make demo` in a checkout. The
offline example uses Make and Python 3.11+.

### If QEMU cannot find efi-virtio.rom

On ARM64 Ubuntu, a minimal QEMU install can omit the firmware for the
network device that prepares the first guest image. Run `ansi-coworker setup`
and accept the `ipxe-qemu` repair. If you already connected Linear, choose
**Repair host or service configuration**. You can also fix an earlier
installation with the following commands.

```sh
sudo apt-get update
sudo apt-get install ipxe-qemu
ansi-coworker start
ansi-coworker doctor --only services --only https
```

Keep your Linear app, credentials and Funnel address. If first startup
failed before the services were enabled, run `ansi-coworker setup` and
choose **Startup** to enable **Always on**.

### If ansi doctor fails during setup

The wizard checks the local ansi profile, journal and workspace before
opening a tunnel. It checks the installed workspace again before saving
the receiver settings. If a check fails, run this in a private terminal.

```sh
ansi-coworker doctor --workspace
```

This runs the same local `ansi doctor` with the wizard's model settings.
It uses the installed workspace if present and the `live/` template on a
first run. It works before Linear authorization and makes no model request.
Read the `[error]` lines locally. Details can contain private information.
Keep the journal and saved answers in place.

After fixing the failed check, repeat `ansi-coworker setup`. If a temporary
Cloudflare tunnel stopped, replace **both** the redirect URI and the webhook
URL on the same Linear OAuth app with the URLs from the new tunnel.

## Choose a public endpoint

Setup checks the local Tailscale status, Unix socket support and current
routes. It recommends Funnel when those checks pass. Press Enter to take
the recommendation or choose a different endpoint. Publishing always
requires your approval.

| Choice | How it works |
| --- | --- |
| [Tailscale Funnel](#tailscale-funnel) | A stable public `https://<device>.<tailnet>.ts.net` URL. Requires Tailscale on the host and permission to use Funnel. No domain or separate proxy needed. |
| Temporary Cloudflare Quick Tunnel | For test data. After explicit consent the wizard installs the pinned cloudflared client and opens a public `trycloudflare.com` URL. Cloudflare terminates TLS and can see the authorization callback and webhook contents. No domain is needed. The URL lasts only as long as that tunnel. [Cloudflare terms](https://www.cloudflare.com/website-terms/) apply. |
| Permanent HTTPS hostname | Enter an existing origin such as `https://ansi.example.org`. Use the default HTTPS port without a path. Point your reverse proxy at `127.0.0.1:8787` using the generated `~/.local/state/ansi-coworker/Caddyfile` as a template. The wizard leaves your DNS, certificates and running proxy under your control. See [HTTPS deployment](deployment.md#configure-https-and-authorize). |

Publish GET `/oauth/callback` and POST `/webhooks/linear`. Add POST
`/webhooks/github` only for [PR feedback](#connect-github). Keep the
port and runtime private. For a tunnel, the target is a private Unix
socket. Setup checks the TLS certificate, callback, signed request
bytes, delivery headers and blocked paths before collecting app secrets.

Cloudflare can assign a Quick Tunnel URL before it works. First, setup
waits up to 45 seconds for the address. It then sends test requests
through that address back to this computer. You can leave the terminal
open while it runs. No action in Linear is needed yet.

For a new Quick Tunnel or Funnel, setup retries temporary DNS, TLS,
connection and gateway failures for up to two minutes. It shows the last
failure as it waits. If the check times out, retry with the same address.
For repeated failures, check outbound access to the tunnel provider.
If setup reports a wrong route, missing signature or exposed private
path, correct the proxy before retrying.

### Tailscale Funnel

Linear needs an address reachable from the public internet. **Funnel makes
the two Linear routes public.** Tailscale Serve alone limits access to your
tailnet. Both guided tunnels keep the GitHub webhook closed until you
explicitly enable PR feedback in the wizard.

1. On macOS, use the [open-source Tailscale daemon](https://tailscale.com/kb/1065/macos-variants)
   for Unix socket support. If you're using the App Store or standalone
   GUI app, choose Quick Tunnel with test data or your own HTTPS proxy
   to keep your current Tailscale installation. On Linux,
   [install Tailscale](https://tailscale.com/download/linux).
   Use a current client with `unix:` support
   in `tailscale funnel --help`. Your tailnet needs MagicDNS, HTTPS
   certificates and permission to [use Funnel](https://tailscale.com/docs/features/tailscale-funnel).
2. Run `ansi-coworker setup` and choose **1 · Tailscale Funnel**. If
   the host needs to connect, the wizard offers to run `sudo tailscale up`.
   Follow Tailscale's sign-in link in a browser. Keep the link private.
3. Check the hostname and socket before approving publication. The wizard
   asks separately to run `sudo tailscale funnel --bg --https=443` with
   your private `funnel.sock` as its target. Tailscale requires root for Unix
   socket forwarding. If Tailscale asks for admin approval, review the
   policy change. The default can allow all tailnet members to use Funnel.
   The wizard leaves other Serve and Funnel routes on port 443 alone.
   If there's a conflict, choose another endpoint or a different device.
4. Wait for the route checks, then copy both URLs into Linear. New public
   DNS records can take up to ten minutes to appear. Retry the check if
   needed. Keep the device and tailnet names unchanged to retain the URL.

Tailscale remembers the route across reboots, even if you interrupt setup.
Only the setup probe, temporary authorization callback or running receiver
listens on that socket.
`ansi-coworker stop` closes the receiver and leaves the Funnel in place.
`ansi-coworker start` checks the route before starting the agent again.

To remove the public route, stop the agent and run `tailscale funnel status`.
Confirm that port 443 serves **only** this installation's `funnel.sock`,
then run `sudo tailscale funnel --https=443 off`. To switch endpoints, run
`ansi-coworker setup` while the agent is stopped, choose to change the
endpoint and update both URLs in Linear.

## Connect Linear

1. As a workspace admin, choose the [Linear OAuth app](https://linear.app/developers/agents)
   after setup checks your public address.
   - **Use an existing app** to keep an app you already created. Open
     [Linear API settings](https://linear.app/settings/api), select the app under
     **OAuth applications** and compare both URLs with the terminal. Enable
     webhooks on the app itself and check the [event list](quickstart.md#register-the-app).
     Save any changes.
   - **Create a new app** to open a private app form. The wizard generates a
     [manifest](https://linear.app/developers/oauth-app-manifests) with the name
     **ansi**, icon, redirect URI, webhook URL and event subscriptions. Open
     **Create ansi in Linear** and review the form before saving. If you can't
     click the link over SSH, enter `?` at the client ID prompt to print the
     full URL. It contains the public hostname and no credentials.
2. Enter the OAuth client ID, the client secret and the separate webhook
   signing secret. The terminal hides both secrets. Reuse the saved secrets
   when changing URLs on the same app. If you resume a draft with a saved
   client ID, press Enter to keep it. Choosing a new app clears the draft's
   app and access details and keeps the selected public address.
3. Open the private one-use link within ten minutes. As an admin, authorize
   the app for the team you want. Linear requests
   `read,write,app:assignable,app:mentionable` for app identity, activities,
   mentions and delegation. The temporary callback only accepts the current
   authorization. Return to the terminal when the browser says to.
4. Choose a team by number, then select active people by name. Enter one
   or more numbers separated by commas. Filter people by typing a name.
   Use the original numbers to select them. Include yourself for the test.
   Check the names before you apply. Setup verifies the app and team, prepares
   the guest boot files, private workspace and trusted [listener](../plugins/liaison-listener/plugin.yaml),
   and runs `ansi doctor` before saving your grant. Review the listener's
   [host command](../src/ansi_coworker/bridge/listener.py) first. It shares
   the receiver's SQLite store, including tokens. Approve background startup
   separately. If Linear rejects the OAuth exchange, replace the secret,
   correct the client ID or pause. Setup remembers the other answers.
   Decline at review to edit access, pause or discard the draft. Pausing
   a new Quick Tunnel expires its URLs. Authorize again on the next run. Remove the app in Linear if you no longer want it installed.
5. Open a test issue on that team and start the optional conversation check.
   You have two minutes per step, including the time ansi takes to reply.
   - **Post a new comment.** Type `@ansi` and select the agent from the
     mention menu. Paste the exact question and bracketed code from the
     terminal after the mention, then send the comment.
   - **Reply to ansi** in that same thread with the second question and its
     new code. Check the answers yourself. Expect five, then ten.

Setup checks the public route twice. It first tests a temporary listener,
then the running receiver. During the handover it retries temporary tunnel
errors for up to 20 seconds. You can retry on the same address.
If the conversation times out, check the latest session once or try again
with a fresh code. The wizard reports delivery separately from service
startup. A reply without the exact test text and code cannot verify the test.

The wizard reads the team directory during setup and when you edit access.
It stores the verified IDs in `receiver.env` and display names in the private
`linear-names.json` file. An older installation can show ID suffixes until
you update access. For `--prepare-only` or unattended configuration, use
**Copy ID** in Linear for the team and each allowed person, then authorize
after starting the receiver as in the [manual guide](quickstart.md#connect-a-test-team).

For board changes and project creation, see [adapt the agent](adapt.md).

### If Linear reports an invalid redirect URI

Linear checks the redirect URI before it contacts this computer. In
[API settings](https://linear.app/settings/api), open the OAuth app for the
client ID you entered. Add the wizard's exact **Redirect URI**, including
`/oauth/callback` with no trailing slash. The separate **Webhook URL** ends
in `/webhooks/linear`. If your tunnel changed, update both URLs. Save the
app and reopen the private authorization link while it is valid. If it
expired, run `ansi-coworker setup` again and reuse the existing app.

### If Linear creates a session but ansi never answers

GitHub is optional. Linear expects an initial activity within ten seconds
of a new session. **Check all connections** verifies the public route and
the app’s access to your team. To investigate a timeout, leave the tunnel
running and run this on the receiver host.

```sh
ansi-coworker status
ansi-coworker doctor --only services --only https --only delivery
```

The delivery check reads one page of up to 25 recent Linear sessions and
selects the newest one for this app and team. Match its UTC time to your test.
The check requests only IDs and creation times. It makes no model call,
sends no activity and leaves the queue and credentials unchanged.

* **No accepted webhook** means this installation has no record of accepting
  the original session. In the Linear OAuth app, check that the webhook is
  enabled and points to the HTTPS address from setup plus `/webhooks/linear`.
  A new Cloudflare Quick Tunnel gets a new hostname. Update both the webhook
  and OAuth redirect URLs if the hostname changed.
* **First activity confirmed** means Linear returned a receipt. The first
  time measures the delay from session creation to local acceptance.
  The second measures the additional wait for the receipt. If confirmation was
  prompt but the final reply is missing, [check the listener and model](linear.md#check-a-quiet-thread).

**Test a conversation in Linear** checks local records for a signed
delivery, a completed turn and a response receipt. It never polls Linear.

* If the wizard keeps waiting for a comment, check the **current** webhook
  URL and **Agent session events** on the OAuth app. Select the agent from
  the mention menu in a **new top-level comment** on an open issue in the
  selected team. If Linear reports HTTP 401, check the signing secret and
  the host clock.
* If the receiver rejects a signed session, the wizard and
  `ansi-coworker status` show the HTTP status and a local hint. For HTTP
  403, check the app’s identity, team access and allowed user IDs. The
  receiver keeps only the last rejection time, status and fixed hint.
  The next accepted request clears it. Unverified requests cannot set it.
* If the acknowledgment is pending or held, check `ansi-coworker status`
  and [inspect the delivery queue](linear.md#find-a-blocked-reply).

After a timeout, choose **Test a conversation in Linear** in
`ansi-coworker setup` for fresh codes. Leave a working tunnel running.

After updating an existing checkout, run `ansi-coworker setup`, choose
**Reload saved settings and keep the tunnel**, then **Test a conversation
in Linear**. Reload restarts active services, so let any current work finish
first. The receiver looks up and caches the application ID for the saved
OAuth client. You can keep the same grant, tunnel and webhook URL.

## Connect GitHub

Choose **Connect GitHub** at the end of setup, or run the following command
on the receiver host. You can keep the agent and tunnel running.

```sh
ansi-coworker setup --github
```

If you started on an older release, run `git pull --ff-only` first. The
wizard can install the new ansi binaries and boot files without changing
your Linear authorization or workspace. If you already created an App,
choose **Resume GitHub App installation** to finish connecting it.

Choose a GitHub App to work on code, or **Personal token** to answer questions
about one repository. Review who can use ansi in your Linear team. Those
users can share repository content with the model and the people reading
the issue. Creating branches and PRs can trigger GitHub Actions.

### Install a GitHub App

1. Choose **Register a GitHub App in your browser**. Press Enter for your
   own account or type your organization login. Leave PR feedback on to
   receive comments, inline comments and submitted reviews on linked PRs.
2. Review the permissions and the webhook address. Approve registration
   and open the private link in your browser within ten minutes.
   If you’re using SSH, first paste the command from setup into a second
   terminal on the computer with your browser. Enter your usual SSH alias
   or `user@host` when prompted. Leave the command running until the GitHub
   installation page loads, then press Ctrl+C in the second terminal.
3. Choose **Continue to GitHub**. Review the prefilled private app and
   approve creation. GitHub generates the App key and webhook secret. The
   wizard exchanges the one-use code and stores the key as
   `github-app-<id>.pem` in your private state directory. Keep this file.
4. The same browser tab opens GitHub’s installation page. If it doesn’t,
   open the installation link printed in the terminal. Choose **All
   repositories** or **Only select repositories**, then click **Install**.
   Return to the wizard and press Enter. Verify the owner and repository
   count. The account owner can give PR feedback by default. For an
   organization, choose one trusted GitHub username.
5. Apply the connection. When the receiver is running, the wizard tests
   the public route with a valid signature and a deliberately altered
   request. Check a real delivery on your next linked draft.

Creating the App in GitHub is separate from activating it locally. If
you pause after the key is saved, run `ansi-coworker setup --github`
and choose **Resume GitHub App installation**. The wizard reads
`github-app.pending` and prints the installation link again. Declining
activation keeps the registration and key.
To abandon it, delete the unused App in GitHub before removing its private
key and pending registration from local state.

### Use an existing GitHub App

Choose **Use an existing GitHub App** to reuse a key or register the App
manually. This also works without forwarding an SSH port.

1. [Create a GitHub App](https://github.com/settings/apps/new) for your
   account or organization. Use a unique name and your GitHub profile or
   project page as the homepage. No OAuth callback is needed.
2. Under **Repository permissions**, give **Contents** and **Pull requests**
   read and write access and **Issues** read access. Leave unrelated permissions
   off. For optional PR feedback, use the wizard's webhook URL and a new random
   secret. Subscribe to **Issue comment**, **Pull request review comment**
   and **Pull request review**. Keep SSL verification on. Otherwise turn off
   the webhook. You can enable it later.
3. On the App's **General** page, note the numeric **App ID** and generate a
   private key. Store it outside the checkout and guest workspace. Set the
   file mode with `chmod 600 /path/to/your-app.pem`. Keep the file in place.
4. Choose **Install App**, select the account and approve **All repositories**
   or **Only select repositories**. The installation ID is the number at the
   end of the installation settings URL. Use one installation per Coworker.
   Manage repository access in GitHub whenever you like.
5. Give the wizard the App ID, installation ID and path to the key. If you
   enabled feedback, enter the same secret in the hidden prompt. Check the
   number of accessible repositories before applying. For personal
   installations ansi follows the account owner. For an organization, enter
   the GitHub username whose feedback should wake ansi.

### What applying GitHub access does

For both registration methods, the wizard downloads the official GitHub MCP
Server v2.3.0 and verifies its checksum. It reuses the prebuilt ansi v0.11.0
release in the private cache, downloading it once if needed. No Rust toolchain
is required. Setup checks [both MCP policy hooks](runtime.md#verify-mcp-call-hooks)
before connecting. App authentication uses OpenSSL. The App profile uses the bundled coding workspace
with your existing model, journal and Linear grant. Your original workspace
and personal ansi profile stay in place. Let active turns finish before
applying changes because the receiver and runtime restart.

### Ask for a change

Select **@ansi** in a new Linear comment. Try asking which repositories
it can access. Then start a request with `Open a PR in owner/repo`, for example

> @ansi Open a PR in owner/client to fix the README example using the latest interface in owner/library. Run the example tests.

You can also reply `/pr owner/client` followed by your instructions. This
works if the first mention didn't include a verifiable source comment.
Use the actual repository name. An authenticated request from an allowed
Linear user authorizes one new draft in that destination. Reviews, files
and quoted issue context cannot authorize a new PR.

The [Git plugin](../plugins/github-work/plugin.yaml) uses short-lived
installation tokens on the host. It shallow-clones the default branch and
passes a source snapshot to the offline guest. The agent can inspect other
installed repositories and run tests using the tools and dependencies
available there. The snapshot excludes Git history, submodule contents
and files omitted by `git archive`. The plugin publishes only selected
regular files or deletions, with a 24 MiB encoded submission limit.
It excludes GitHub Actions workflow edits. The host checks the repository
identity and creates a fresh `ansi/` branch and draft PR. Review and merge
on GitHub. Check for an existing branch if publication was interrupted.

### Review a draft

With the App webhook enabled, ansi links each new draft to the Linear
thread that requested it. Leave a conversation comment, an inline comment
or a submitted review from the connected account. No mention or command
is needed. For example, try **Please cover the empty response in the test.**

1. ansi reads the feedback and checks the current draft. Questions get an
   answer in Linear. Approvals and empty reviews are informational. Each
   inline comment is delivered separately, even in a submitted review.
2. For a clear change request, ansi edits the draft in its offline guest,
   runs available tests and pushes one follow-up commit to the same branch.
   This can trigger CI. If someone else pushed, the PR is closed, the base
   changed or the draft is ready for review, ansi leaves the branch alone.
3. Check the original Linear thread for the change summary, tests and
   commit link or a blocker. Review and merge on GitHub when ready.

Reply `unwatch PR owner/repo#42` in Linear to stop. Use
`watch PR owner/repo#42` to follow another PR. Watching someone else's PR
only enables updates in Linear. See [PR routing](linear.md#watch-a-pull-request).

Already using the App with signed feedback? After updating the checkout,
restart the receiver and runtime to load the new agent and webhook handler.
You can reapply the saved settings with `ansi-coworker setup --github`
by choosing **Change access, credentials or PR events**, selecting **Use an
existing GitHub App** and reusing your credentials and webhook secret. This keeps the tunnel
running. The wizard reuses the private runtime and keeps the previous
coding workspace on disk.

### Read-only access

Choose **Personal token** and enter one `owner/repo`. Create a fine-grained
personal access token for just that repository with read access to Contents,
Issues and Pull requests. Paste it at the hidden prompt. For optional PR
feedback, configure a repository webhook with the URL and secret from
setup, JSON delivery, SSL verification and the three events above.
After the first answer, reply `watch PR #42` with the actual number.

### Manage GitHub

For an App, choose **Verify PR feedback** in `ansi-coworker setup` to
compare the registered webhook URL and events with this installation.
You can approve an update to a stale URL. A successful signed route check
shows when the receiver was reachable. Confirm GitHub delivery separately
under **Recent Deliveries**.

Run `ansi-coworker doctor --only feedback --only signature` to check the
App settings and public route without changing either. The receiver should
reject an altered request with HTTP 401 and accept a signed ping with HTTP
200. A 404 can mean the proxy has no route for `POST /webhooks/github`.
The HTTPS check alone does not test GitHub signatures.

If you use the older `coworker-linear-proxy.service` user service, run
`ansi-coworker setup --github` and press Enter to keep your settings.
For a matching Caddy template, setup offers to enable the route, validates
the proposed file, saves a private backup and restarts the proxy. It checks
Linear and GitHub and restores the previous file if restart or verification
fails. Turning off feedback or disconnecting also offers to close the route.

For a custom proxy, forward `POST /webhooks/github` to the same receiver as
Linear. In the [Caddy template](../deploy/Caddyfile), uncomment the
`@github` and `handle @github` blocks only. Keep the explanatory line
commented. Validate the active file and restart the proxy because the
template disables Caddy’s admin API. If an older Quick Tunnel blocks the
webhook, run `ansi-coworker stop` and repeat setup, then update both Linear
URLs and the GitHub webhook URL.

Run `ansi-coworker setup --github` to change access, rotate credentials
or disconnect. The wizard stores the private key path or personal token and
optional webhook secret in a private `github.env` next to `receiver.env`.
Uninstall the App or revoke your token and remove its webhook on GitHub
when disconnecting. The [Linux packing-list demo](draft-pr.md) has its own
publishing setup.

## Manage the installation

Run commands as the user who ran setup.

| Command | Effect |
| --- | --- |
| `ansi-coworker status` | Inspect local processes, access, listener health and recent activity. A missing or mismatched Funnel or temporary tunnel returns a failing exit code. |
| `ansi-coworker setup --check` | Inspect the host, saved connections and process status locally without contacting the providers. |
| `ansi-coworker doctor` | Check the live model, receiver, listener, HTTPS, Linear grant and configured GitHub access and feedback. The model check can incur a charge. |
| `ansi-coworker stop` | Stop this installation's receiver, runtime and temporary tunnel. Keep Funnel, credentials, authorization, workspace and journal. |
| `ansi-coworker uninstall` | Stop the guided installation and [disconnect Linear](#disconnect-linear). |
| `ansi-coworker start` | Start an authorized installation with a valid endpoint. Repeated starts reuse the processes. |
| `ansi-coworker setup` | Resume setup or see the current installation. Choose a repair, start or stop services, test a conversation or check connections without a model request. Update **both** URLs in Linear when the hostname changes. |
| `ansi-coworker configure` | Choose **Change who can use ansi** to replace the allowed list by name and reload active services on approval. Use `--only actor_ids` for manual UUID entry. Restart after manual changes. |

For unattended operation on Linux, select [Always on](#linux-startup)
in setup or use the [machine-wide deployment](deployment.md) with permanent HTTPS.

### Check one connection

Use `ansi-coworker setup --check` for local checks. Run `doctor` to
contact the providers. It reports each result even if an earlier check
failed. To check just Linear and GitHub access, run

```sh
ansi-coworker doctor --only linear --only github
```

| Pass to `--only` | What it checks |
| --- | --- |
| `profile` | The default model and local credentials |
| `model` | A live model request, which can incur a charge |
| `services` | Receiver, listener and local delivery health |
| `https` | The public Linear routes and private path restrictions |
| `linear` | The stored app identity and its access to your team |
| `delivery` | Compare the [latest matching Linear session](#if-linear-creates-a-session-but-ansi-never-answers) with this host’s first activity receipt. Runs only when selected. |
| `github` | Repository access using the installed App or token |
| `feedback` | The GitHub App webhook address and event subscriptions |
| `signature` | The receiver accepts a signed GitHub ping and rejects a tampered one |

With `--only`, the selected checks determine the exit status. Only
`--only model` requests a model response. To check the webhook end to end,
also confirm a real delivery in GitHub. If the registered URL is stale,
choose **Verify PR feedback** in setup to review and approve the new URL.
Running `doctor` leaves the registration unchanged.

### How setup applies changes

The [installation operations](../src/ansi_coworker/operations.py) work
without a terminal. Click and Rich collect answers, display plans and
present the results.

1. **Inspect** reads local settings, host capabilities, available tools,
   installed files and service state. A fresh host can be inspected before
   it has an agent or a Linear grant.
2. **Plan** compares the requested settings with that snapshot. The
   interactive review and TOML preview use the same calculation. Planning
   makes no provider requests or file changes.
3. **Apply** requires approval and checks the reviewed inputs again under
   the installation lock. If settings changed during review, inspect and
   review a fresh plan. Tool installation, activation and startup have
   separate approvals.
4. **Verify** returns one result per selected connection. A failed check
   can suggest a repair. Applying that repair requires a separate plan.

The receiver uses one combined environment. Inspection, planning and
startup validate Linear and GitHub credentials together. If the two hooks
share a secret, `setup --check` reports the conflict. Rotate one webhook
secret with `configure --only webhook_secret` or `setup --github` and
set the same new value at the corresponding provider.

Endpoint changes use the same approval path. A Tailscale login and a
public Funnel are separate actions. Setup rechecks port 443 and the
device address before publishing. The browser callbacks for Linear and
GitHub pass private links to the terminal only while the local callback
server is listening.

Snapshots and plans can contain credentials. Keep them in memory and use
the terminal's redacted review when sharing diagnostics.

### Disconnect Linear

Run `ansi-coworker uninstall` as the user who ran setup.
It reads the wizard’s private settings, stops its processes, revokes the
Linear refresh token, disables delivery and retires active threads. You
can run it again safely. To pause and resume later, use `stop` instead.

Program files, credentials in `receiver.env` and `runtime.env`, workspace,
plugins, model profile and local history remain on disk. Check the app in
Linear’s integration settings. Manage Tailscale Funnel and GitHub access
separately. To reconnect, run setup again and start a new Linear thread.

For a manual installation, stop both processes and run `ansi-coworker
uninstall` with the original receiver environment loaded. An explicit
`ANSI_LINEAR_STATE_DIR` always selects that installation.

### Files and recovery

The wizard keeps unfinished answers, including any secrets entered so
far, in `~/.local/state/ansi-coworker/setup.pending`. Declining at review or
running `ansi-coworker setup --discard-draft` removes the draft. Setup
reuses completed directories and preserves existing workspace edits.
Cancelling before startup completes stops processes created by that run.
A temporary URL can change when you resume.

The receiver reads `receiver.env`. Setup stores API keys in `runtime.env`
in that same private directory. For Codex it saves only a custom `CODEX_HOME`
path if needed for restarts. The model profile is `~/.ansi/models.toml`.
If you manage an existing model key externally, provide it again when
starting the runtime. Never put secrets in issues, shell history, the
checkout or the guest. The wizard accepts literal `KEY=value` assignments
and preserves comments. Keep custom shell expressions in a
[manual installation](quickstart.md#connect-a-test-team).

New installations keep ansi sessions in
`~/.local/state/ansi-coworker/journal/ansi.sqlite`. Both the workspace check
and the background runtime use this journal. You can keep using ansi with
your personal session history, even if an older version created it.
Setup shows the selected database at review. Existing installations without
the `journal/` directory keep their original `~/.ansi/ansi.sqlite`. Back up
and restore the selected journal together with `bridge.sqlite`, which records
the listener's position in that journal.

For a wrong client or secret, stop the managed processes, correct the
setting with `ansi-coworker configure` and rerun setup. Keep the same
team and client after authorization. Stopping services leaves the grant
active. See [diagnostics and revocation](quickstart.md#stop-or-investigate)
before retiring a host.

## Unattended setup

Copy the [editable TOML example](../config/setup.toml.example) outside the
checkout and guest. Fill in the four public settings. Have the deployment's
secret manager supply `LINEAR_CLIENT_SECRET` and `LINEAR_WEBHOOK_SECRET`.
Never put secrets in TOML or command arguments.

```sh
test -e "$HOME/ansi-coworker.toml" || install -m 0600 config/setup.toml.example "$HOME/ansi-coworker.toml"
```

Configure your model first. Preview or apply without prompting.

```sh
ansi-coworker setup --config "$HOME/ansi-coworker.toml"
ansi-coworker setup --config "$HOME/ansi-coworker.toml" --apply
```

Repeat apply to resume. Use `ansi-coworker configure --config FILE --apply`
for edits. Include only settings to change. To rotate both secrets, set
`rotate_secrets = true` and supply both new secrets. Remove the flag
after rotation. Unattended apply prepares files and leaves network
exposure, OAuth and startup pending. Interactive `setup --prepare-only`
has the same stopping point.

## Connect the prepared host

Run `ansi-coworker setup` to finish authorization and startup interactively.
For separate foreground processes, follow the [manual quickstart](quickstart.md#prepare-the-host).
Use the shared path exports and skip the file and plugin installation
steps. In the runtime terminal, select the same journal shown at review
before running any ansi commands. For a new installation, run

```sh
export ANSI_SESSION_STORE="$ANSI_LINEAR_STATE_DIR/journal/ansi.sqlite"
```

Use [Authorize and start](quickstart.md#authorize-and-start) with
your existing receiver file, boot files and model profile.
