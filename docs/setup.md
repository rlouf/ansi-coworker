# Set up ansi-linear

From a clean checkout on the Linux host, run one command as the user
who will run ansi.

```sh
./ansi-linear setup
```

The [launcher](../ansi-linear) uses [uv](https://docs.astral.sh/uv/)
and the lockfile. With the checkout's virtual environment active you can
use `ansi-linear setup` and `ansi-linear configure` directly. Use a private
terminal. The wizard asks for the two app secrets with echo off.

Setup prepares one user’s [foreground installation](quickstart.md#connect-a-test-team).
Have a public HTTPS hostname and permission to create an agent app in
a test workspace. You'll authorize the app and start the processes
[after setup](#connect-the-prepared-host). If you already run the
[systemd deployment](deployment.md), manage it as the existing service
account using that guide. Keep one receiver and one journal per installation.

## Check the host

Run `./ansi-linear setup --check` at any time. It checks local
prerequisites before asking for app credentials. It makes no model
request and starts no services.

| If the check fails | What to do |
| --- | --- |
| Private storage | Use a dedicated non-root Linux user with at least 1 GiB free. Keep the checkout separate from `~/.local/state/ansi-linear` and `~/.local/share/ansi-linear`. Use real directories owned by that user with mode `0700` and private files with mode `0600`. Keep other files outside the guest's `work/` parent. |
| Workspace or plugin conflict | Inspect any existing installation. [Retire old plugin names](linear.md#upgrade-an-existing-installation) and keep just one global `liaison-listener`. Back up the journal and store together before repairing a partial installation. |
| Missing or incompatible ansi | [Install the pinned tools](quickstart.md#install-the-local-tools). Keep `ansi`, `ansi-runtime` and `ansi-shell-guest` from v0.10.0 together on `PATH`. Install curl for the verified boot download. |
| QEMU or KVM | Use x86-64 Linux with virtualization enabled. Install `qemu-system-x86`. Have the administrator grant this account KVM group access and sign in again. |
| Default model | [Configure one default model](adapt.md#change-the-model) in `~/.ansi/models.toml`. Supply its provider credential to setup and the runtime through your secret manager. Keep that key out of the receiver. |

On an unsupported host, choose the offline example when prompted or
run `make demo`. Setup exits with a nonzero status until the host is ready.

## Answer the prompts

1. Enter your **public HTTPS origin**, for example `https://ansi.example.org`.
   Use the default HTTPS port and omit paths. Copy the exact redirect and
   webhook URLs into [your Linear agent app](quickstart.md#register-the-app).
   Follow the event checklist there and optionally upload [the icon](../assets/ansi.png).
2. Enter the OAuth client ID. Use **Copy ID** for the test team and
   for each allowed human, starting with yourself. Separate multiple user
   UUIDs with commas. Only include people allowed to share content with
   this model and thread.
3. Enter the OAuth client secret and the separate webhook signing secret.
   Review the proposed changes. On a new installation, confirming downloads
   the [verified boot bundle](runtime.md#linux-guest-boot-on-ansi-v0100),
   prepares the live sample, installs the [trusted listener](../plugins/liaison-listener/plugin.yaml)
   and runs `ansi doctor`. Review [the host command](../src/ansi_linear/bridge/listener.py)
   first. The listener shares the receiver's private store, including tokens.
4. The last step activates `~/.local/state/ansi-linear/receiver.env`.
   New installations leave project creation, board changes, MCP reads
   and GitHub publishing off. Existing settings remain in place.

**Pause and resume.** Press Ctrl-C and repeat the same command. Completed
answers, including any secrets entered so far, are kept in a mode `0600`
file named `setup.pending` beside `receiver.env`. Declining at review or
running `./ansi-linear setup --discard-draft` removes the unfinished answers.
If an install step fails, correct the problem and retry. Setup reuses
completed directories and leaves the previous receiver file active until
the new one is ready. It never resets an existing workspace or journal.

## Connect the prepared host

[Configure HTTPS](deployment.md#configure-https-and-authorize) for the
foreground receiver. Forward only the callback and signed webhook to
`127.0.0.1:8787`. Open two private shells at the checkout root and
run this block in **both**.

```sh
umask 077
export PATH="$PWD/.venv/bin:$HOME/.local/opt/ansi-0.10.0/bin:$PATH"
export ANSI_LINEAR_STATE_DIR="$HOME/.local/state/ansi-linear"
export ANSI_LINEAR_WORKSPACE="$HOME/.local/share/ansi-linear/work/live"
```

**Receiver shell.** With no model key in this shell, use
[Authorize and start](quickstart.md#authorize-and-start) through the
browser confirmation. On subsequent starts with an active grant, load
the receiver file and run `ansi-linear serve --port 8787`. Skip generating
a new link.

**Runtime shell.** Supply the provider credential here. The wizard has
already prepared the model's workspace and boot files. Keep the receiver
environment out of this shell.

```sh
export MINIMAL_VM_KERNEL="$HOME/.local/share/ansi-linear/boot-v0.10.0/vmlinuz"
export MINIMAL_VM_INITRD="$HOME/.local/share/ansi-linear/boot-v0.10.0/initramfs.cpio.gz"
cd "$ANSI_LINEAR_WORKSPACE"
export ANSI_SHELL_WORKSPACE_ROOT="$(dirname "$PWD")"
ansi doctor && ansi runtime serve
```

[Ask the first question](quickstart.md#ask-without-changing-the-issue).
Check delivery in the original thread. See [diagnostics and removal](quickstart.md#stop-or-investigate)
if a reply is missing or you're done testing.

## Revisit one setting

Run `./ansi-linear configure` to choose a setting, or go straight to it.

```sh
./ansi-linear configure --only actor_ids
```

Enter the complete replacement list or press Enter to keep it. For
`endpoint` changes, also update the proxy, redirect and webhook in Linear.
Restart the receiver with the updated environment. Keep the same team
and OAuth client once the grant is bound. Changing the allowlist cannot
recall a delivered activity.

The wizard reads literal `KEY=value` lines without executing the file.
It preserves comments and untouched assignments. If you have custom shell
expressions, keep using the [manual setup](quickstart.md#connect-a-test-team).

## Unattended setup

Copy the [editable TOML example](../config/setup.toml.example) outside the
checkout and guest. Fill in the four public settings. Have the deployment's
secret manager supply `LINEAR_CLIENT_SECRET` and `LINEAR_WEBHOOK_SECRET`.
Never put secrets in TOML or command arguments.

```sh
test -e "$HOME/ansi-linear.toml" || install -m 0600 config/setup.toml.example "$HOME/ansi-linear.toml"
```

After editing, preview the plan. The second command applies it. Neither
command reads terminal input.

```sh
./ansi-linear setup --config "$HOME/ansi-linear.toml"
./ansi-linear setup --config "$HOME/ansi-linear.toml" --apply
```

Repeat the apply command to resume. For later changes use
`./ansi-linear configure --config "$HOME/ansi-linear.toml" --apply`.
Include only the settings to change. Existing secrets are reused even
if the environment contains different values. To replace both, explicitly
set `rotate_secrets = true` in the file and supply both new secrets.
Remove that setting after rotation. Authorization and the live check
remain pending until you [connect the prepared host](#connect-the-prepared-host).
