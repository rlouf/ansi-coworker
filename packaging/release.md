Coworker now recovers saved replies after an interrupted notification.
It checks the local queues every five seconds while idle, without polling
Linear or GitHub. `ansi-coworker status` flags stalled work and mismatched
journals. Late events can no longer reopen a finished turn.

### Upgrading from v0.1.0

Let active work finish, run `ansi-coworker stop` and back up the bridge
state and ansi journal together. The first start migrates the store in place.
To roll back, restore the pre-upgrade pair with v0.1.0.
If you see `journal_mismatch`, [restore the matching pair](https://github.com/rlouf/ansi-coworker/blob/v0.1.1/docs/linear.md#inspect-and-recover)
before restarting. Never reset the cursor.

Follow the [upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.1.1/docs/setup.md#switch-launchers-or-upgrade).
Stopping a temporary Cloudflare tunnel expires its URL.

### Apple Silicon macOS

```sh
brew install rlouf/tap/ansi-coworker
ansi-coworker
```

### x86-64 Ubuntu with KVM

```sh
curl -fsSL https://github.com/rlouf/ansi-coworker/releases/latest/download/install.sh | sh
```

Both archives include Python and the ansi 0.11.0 CLI, runtime and guest helper.
For a manual install, verify the archive with its `.sha256` file, extract it
and run `bin/ansi-coworker` inside the extracted folder. Keep the folder together.

See the [setup and upgrade guide](https://github.com/rlouf/ansi-coworker/blob/main/docs/setup.md).
