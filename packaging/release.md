Setup now asks whether to **use an existing Linear app** or **create a new app**.
Choose the existing app if you already registered one. When resuming a draft,
press Enter to keep the saved client ID and credentials.

For a new app, open **Create ansi in Linear**. The private app form includes the
icon, exact redirect URI, webhook URL and event subscriptions. If your terminal
can't open the link, type `?` at the client ID prompt to print the full URL.

If Linear reports an invalid redirect URI, [check the two URLs](https://github.com/rlouf/ansi-coworker/blob/v0.2.2/docs/setup.md#if-linear-reports-an-invalid-redirect-uri)
on the existing OAuth app before authorizing again.

On ARM64 Ubuntu, setup installs `ipxe-qemu` with QEMU and checks for
`efi-virtio.rom` before first boot. For a minimal QEMU installation that
already failed to start, run `sudo apt-get install ipxe-qemu` followed by
`ansi-coworker start`. Your Linear app and settings stay in place.

### Upgrading

Let active work finish and run `ansi-coworker stop`. Keep the bridge database and
ansi journal together. Follow the [upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.2/docs/setup.md#switch-launchers-or-upgrade).
Stopping a temporary Cloudflare tunnel expires its URL.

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

See the [setup and upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.2/docs/setup.md).
