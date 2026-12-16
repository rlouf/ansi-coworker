Linux ARM64 is now a native release target alongside Linux x86-64 and Apple Silicon.
On a DGX Spark or another ARM64 Linux host with KVM, use the same installer as on x86-64.

On Linux with systemd, choose **Always on** at the first prompt for boot startup,
crash recovery and operation after SSH logout. Use Tailscale Funnel or a stable HTTPS
hostname. Setup enables login lingering for your account. **On demand** stays
the default and supports temporary Cloudflare tunnels.

### Upgrading

Let active work finish and run `ansi-coworker stop`. Keep the bridge database and
ansi journal together. Follow the [upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.0/docs/setup.md#switch-launchers-or-upgrade).
On an existing Linux installation, choose **Startup** in the setup dashboard
to opt in. Stopping a temporary Cloudflare tunnel expires its URL.

### Apple Silicon macOS

```sh
brew install rlouf/tap/ansi-coworker
ansi-coworker
```

### ARM64 or x86-64 Ubuntu with KVM

```sh
curl -fsSL https://github.com/rlouf/ansi-coworker/releases/latest/download/install.sh | sh
```

All three archives include Python and the ansi 0.11.0 CLI, runtime and guest helper.
For a manual install, verify the archive with its `.sha256` file, extract it
and run `bin/ansi-coworker` inside the extracted folder. Keep the folder together.

See the [setup and upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.0/docs/setup.md).
