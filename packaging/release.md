### Diagnose and repair GitHub webhooks

If Linear works but PR comments do not reach Coworker, run
`ansi-coworker doctor --only feedback --only signature`. The check now
shows the HTTP status returned by the public endpoint and what the
receiver should have returned. It leaves your configuration unchanged.

For the older `coworker-linear-proxy.service` on Linux, run
`ansi-coworker setup --github` and press Enter to keep your GitHub settings.
If the route is missing and the Caddy configuration matches the template,
setup offers to enable it. With your approval, it validates the change,
backs up the file, restarts the proxy and checks both Linear and GitHub.
If restart or verification fails, setup attempts to restore the previous
configuration. Turning off PR feedback also offers to close the route.

For other proxies, see the [GitHub webhook guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.3/docs/setup.md#manage-github).

### Upgrading

Let active work finish and run `ansi-coworker stop`. Keep the bridge database and
ansi journal together. Follow the [upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.3/docs/setup.md#switch-launchers-or-upgrade).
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

See the [setup and upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.3/docs/setup.md).
