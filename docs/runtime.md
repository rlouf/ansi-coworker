# Run the sample with ansi

Use [uv](https://docs.astral.sh/uv/) and run commands from the repository
root. The offline exercise and routing checks work with
[ansi v0.10.0](https://github.com/rlouf/ansi/releases/tag/v0.10.0).
The first SDK install needs network access to the public dependencies.
See the [regression suite](verification.md#run-the-regression-suite) for
the offline, release, VM and draft PR checks. These work without MCP hooks.

## Build ansi with MCP call hooks

Linear and GitHub reads, `make test-live` and `make test-github` use the host checks
in [ansi PR #62](https://github.com/rlouf/ansi/pull/62). Build the same
revision as the [Python SDK](../pyproject.toml) with Rust 1.91+.
These commands put both `ansi` and `ansi-runtime` on your current shell's
`PATH` and leave any system installation intact.

```sh
ansi_src="$HOME/.local/src/ansi-coworker-host"
git clone https://github.com/rlouf/ansi.git "$ansi_src"
git -C "$ansi_src" checkout --detach 487cfbd4ca74082a6027f1b5146d9a99099ce718
(cd "$ansi_src" && cargo build --locked --release --bins)
export PATH="$ansi_src/target/release:$PATH"
make check-hooks
```

In each new runtime or test terminal, repeat the `PATH` export with the same
source directory. Keep the checkout for [Linux guest setup](https://github.com/rlouf/ansi/blob/487cfbd4ca74082a6027f1b5146d9a99099ce718/crates/shell/LINUX.md).
The development build and the published release both report `ansi 0.10.0`.
`make check-hooks` installs and inspects both read manifests in a temporary
profile without connecting to either service or changing your plugins.

## Check the workspace without a model

```sh
ansi --version
make check
make routing
```

`make check` runs `ansi doctor` and `ansi agents graph` inside `workspace/`.
On a fresh profile the doctor may warn about a missing default model and
VM bundle. The graph should show the following edges.

```text
event:linear.request --[subscribes]--> agent:liaison
event:linear.reply --[subscribes]--> agent:liaison
agent:liaison --[publishes]--> event:liaison.update
```

`make routing` starts a temporary runtime with a clean home and a shell
controller that refuses every command. A missing model warning is expected.
It publishes the question twice, the delegation and the reply, then a
question on another issue. The test checks the retry returns the original
event ID and that the two sessions contain three turns and one turn.
It shuts the runtime down and discards its temporary journal. This checks
routing only. The model and VM steps below are separate.

## Linux guest boot on ansi v0.10.0

The [v0.10.0 Linux boot script](https://github.com/rlouf/ansi/blob/v0.10.0/scripts/build_microvm_boot.sh#L469)
opens the same virtio console twice. The second open can fail with
`Resource busy` before the shell starts. The host can report only a
closed channel. `make test-vm` uses a private copy of that release's boot
bundle with one change. The guest opens the console for reading and
writing once, then duplicates that descriptor for standard output.

To use the same workaround on a dedicated Linux host, run the following
once from a reviewed checkout. Use a fresh directory outside the workspace.
The [helper](../src/ansi_coworker/bootstrap.py) uses the Python standard library.
It checks the release archive's SHA-256 for x86-64 or arm64 and requires
one exact match for the affected line before writing the two files.

```sh
mkdir -p "$HOME/.local/share/ansi-coworker"
python3 -I src/ansi_coworker/bootstrap.py boot "$HOME/.local/share/ansi-coworker/boot-v0.10.0"
```

Set these variables in the runtime environment before starting ansi,
including on restarts. The helper leaves installed executables and
cached boot assets untouched.

```sh
export MINIMAL_VM_KERNEL="$HOME/.local/share/ansi-coworker/boot-v0.10.0/vmlinuz"
export MINIMAL_VM_INITRD="$HOME/.local/share/ansi-coworker/boot-v0.10.0/initramfs.cpio.gz"
```

Remove both overrides when upgrading to a release with a corrected boot
bundle. The CLI normally fetches the latest boot assets independently
of its own version.

## Run the task in the VM

Use a regular user on [Linux with QEMU and KVM](https://github.com/rlouf/ansi/blob/v0.10.0/crates/shell/LINUX.md)
or Apple Silicon macOS with vfkit. Configure a default model with
`ansi init` if needed. Keep model credentials on the host. A live run can
incur provider charges and the initial VM setup downloads its image.
For the tested Linux setup, use the [boot instructions above](#linux-guest-boot-on-ansi-v0100).

In one terminal, prepare a clean copy and start a foreground runtime with
a dedicated journal outside the guest workspace.

```sh
uv sync --locked --extra runtime --group example
make reset
mkdir -p .state
ansi -C workspace --session-store "$PWD/.state/sample.sqlite" runtime serve
```

In a second terminal at the same checkout, look up the private socket
of this runtime. Do not expose it on the network. The SDK trusts the host
and has full access to the selected runtime.

```sh
sample_ansi() {
    ansi -C workspace --session-store "$PWD/.state/sample.sqlite" "$@"
}
socket=$(sample_ansi runtime status --json | python3 -c 'import json, sys; print(json.load(sys.stdin)["socket"])')
run=first
sample_event() {
    .venv/bin/ansi-coworker event "$1" --run "$run" --socket "$socket"
}
sample_updates() {
    sample_ansi events tail --type liaison.update --json
}
```

1. **Ask a question.** Run `sample_event question`. Inspect the receipt.
   Use `sample_updates` to read the public answer once the turn commits.
   The text CLI should still be unchanged.
2. **Delegate.** Run `sample_event delegate`. Check `sample_ansi ls` and
   `sample_updates`. Wait for the agent to ask about empty JSON output and
   the session to enter its waiting state.
3. **Resume.** Run `sample_event reply` in the same terminal. This uses
   the task thread and the same issue. Check `sample_updates` for the
   handoff. Inspect the changes with
   `diff -ru --exclude=__pycache__ examples/packing-list workspace/packing-list`.
   A diff exit code of 1 means the files differ. Review the code before
   running any agent-edited files on the host.

To test a restart, stop the first terminal with Ctrl-C while the agent is
waiting. Start the same serve command again and refresh the socket in
the second terminal. Keep the same run name, configuration, working copy
and journal. No poller or scheduled Linear requests are involved.

## Inspect or repeat

- Preview the input without sending it using `.venv/bin/ansi-coworker event delegate`.
- Watch updates as they commit with `sample_ansi events tail --type liaison.update --json -f`.
  Inspect failures with `sample_ansi runtime queue` and the event ID with
  `sample_ansi events trace EVENT_ID`.
- Each step has a stable key. A repeat can return `inserted: false`.
  To start a new exercise, let the old task finish, reset the files and
  set `run=second`. Each run gets a different issue session. Sessions in
  this demo share a single working copy, so run one editing task at a time.
- Stop the foreground server with Ctrl-C. The journal and backups in
  `.state/` remain private to your checkout.

The fixture uses normalized sample events and a process-local signing
secret. It is unsuitable as a public webhook receiver. The example relies
on a trusted operator for input and uses instructions to distinguish
advice from delegation. Use the [Linear receiver and listener](linear.md)
for live questions and replies.
