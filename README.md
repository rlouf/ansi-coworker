# ansi-linear

Try asking an [ansi](https://github.com/rlouf/ansi) agent a question, delegating
a small change and replying later. The exercise uses a packing-list CLI, two
conversation threads and one issue.

**This is a local sample workspace.** Linear is simulated. The example uses
no personal access tokens, installs no OAuth app and sends no comments to
your team. You can use the real ansi runtime to route the same sample events
and, with a model and VM, work on a disposable copy of the CLI.

## Try it offline

With Python 3.11+ and Make, run the following from the checkout.

```sh
git clone https://github.com/rlouf/ansi-linear.git
cd ansi-linear
make demo
make test
```

The demo uses only the Python standard library. It generates an in-memory
signing key, signs the sample events and runs a scripted worker. The
transcript includes this decision.

> **You** — Add --json to the packing list. Preserve the existing text output.
>
> **ansi** — Should an empty JSON list print [] or nothing? I recommend [].
>
> **You** — Print [] for an empty JSON list. Include a Unicode regression test.

The replay ends when the worker resumes. It leaves the implementation
exercise for you or your agent. `make test` runs the fixture suite and the
original CLI's regression tests without installing anything.

## Run the exercise

```sh
make reset
python3 workspace/packing-list/packlist.py jacket "spare socks" café
```

```text
- jacket
- spare socks
- café
```

Read [the task](examples/packing-list/TASK.md) and work in the ignored
`workspace/packing-list/` directory. Each reset backs up the previous copy
under `.state/previous-*/` and restores the [original files](examples/packing-list).
Only reset between runs. This leaves the ansi journal intact.

| Command | What it exercises | Additional requirements |
| --- | --- | --- |
| `make check` | Load the agent, skill and three JSON schemas. Show the event graph. | ansi v0.10.0 |
| `make routing` | Publish through the real Python SDK. Verify duplicate suppression and separate issue sessions. | ansi v0.10.0, Git and uv |
| [Run the agent](docs/runtime.md) | Ask, delegate, wait, reply and inspect the resulting code and tests. | A supported VM host and a configured model |

## Adapt it

Copy [config/example.toml](config/example.toml) to `config/local.toml` to
change the display name and team. The local configuration accepts exactly
two strings, `app_name` (nonempty printable name) and `team` (uppercase key
such as `DEMO`). Keep them stable throughout a run.

The [host package](src/ansi_linear) generates the events. The
[liaison](workspace/agents/liaison.md) receives `linear.request` and
`linear.reply`, then emits `liaison.update`. The [skill](workspace/skills/linear/SKILL.md)
describes how to ask and wait in a particular thread. The [event schemas](workspace/events)
define the normalized payloads. Real OAuth installation, webhook handling and
delivery back to Linear are future integration work.

Licensed under [Apache 2.0](LICENSE).
