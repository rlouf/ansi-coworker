Setup now offers **Codex Subscription** when it detects a file-backed ChatGPT
login. On a remote host, run `codex login status` as the user running setup.
Sign in with `codex login --device-auth` if needed. Coworker uses the existing
login and remembers a custom Codex directory for **Always on**.

Alongside Anthropic and OpenAI, choose **OpenAI-compatible endpoint (API Key)**
to configure the URL, model ID and a separate API key. The wizard shows the
destination before you enter the key. Existing ansi model profiles are preserved.

### Upgrading

Let active work finish and run `ansi-coworker stop`. Keep the bridge database and
ansi journal together. Follow the [upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.1/docs/setup.md#switch-launchers-or-upgrade).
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

See the [setup and upgrade guide](https://github.com/rlouf/ansi-coworker/blob/v0.2.1/docs/setup.md).
