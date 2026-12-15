### Apple Silicon macOS

```sh
brew install rlouf/tap/ansi-coworker
ansi-coworker
```

### x86-64 Ubuntu with KVM

```sh
curl -fsSL https://github.com/rlouf/ansi-coworker/releases/latest/download/install.sh | sh
```

Both archives include Python and the paired ansi CLI, runtime and guest helper.
For a manual install, verify the archive with its `.sha256` file, extract it
and run `bin/ansi-coworker` inside the extracted folder. Keep the folder together.

See the [setup and upgrade guide](https://github.com/rlouf/ansi-coworker/blob/main/docs/setup.md).
