# Packing-list walkthrough

`make demo` runs the offline conversation using the Python standard library.
The three baseline files in [packing-list](../packing-list) stay separate so the
worker can verify the exact contents at a pinned Git commit.

For the live walkthrough run `make test-setup prepare-live` from the checkout.
The `example` dependency group installs `coworker-packing` in that virtual
environment and adds the demo commands and specialist workflow options.
`make prepare-live` assembles an isolated workspace under `examples/packing/live/`.
Only copy that workspace into a dedicated example installation. Follow the
[walkthrough](../../docs/quickstart.md) to enable the project on a test team.
Use `make walkthrough` on Linux for a local run against simulated providers.

Regular `./ansi-coworker setup` uses [live](../../live). It does not install
the example dependency or copy the example files. Keep the example dependency
installed for any store with an active sample profile. Use the installed
`.venv/bin/ansi-coworker` with that profile.
