# ansi-coworker release report

## v0.1.1 recovery and upgrades

Coworker rechecks its queues when a notification is lost and verifies
that the bridge database and ansi journal belong together before resuming.
The [regression run for the recovery changes](https://github.com/rlouf/ansi-coworker/actions/runs/49634453247)
tested an interrupted reply and a replaced journal on Linux and Apple
Silicon with ansi 0.11.0 and local provider fixtures. Linux also exercised
the guest and a cold restart of the installed services.

Before [upgrading](setup.md#switch-launchers-or-upgrade), stop both services
and back up the bridge state and journal together. The first start migrates
the store from schema 5 to 6. For rollback, restore the pre-upgrade pair
with the previous release. See [recovery instructions](linear.md#inspect-and-recover)
and [published downloads](https://github.com/rlouf/ansi-coworker/releases/latest).

## Original v0.1.0 rehearsal

The results below cover the 14 December 2026 rehearsal, before
[v0.1.0 shipped](https://github.com/rlouf/ansi-coworker/releases/tag/v0.1.0).
It used real ansi and synthetic providers. Live Linear delivery, the picker,
a real model and installation by a second operator were outside that run.

### Draft release notes

Ask a question in a Linear thread or delegate the sample CLI change from
the assignee picker. The signed webhook wakes ansi. A question can wait
across a restart. Reply in the thread to resume the work. The sample
worker tests the change, uploads a private patch and leaves the issue in
review. The human assignee decides whether to accept it.

Start with the [short conversation](../README.md), [local walkthrough](quickstart.md#install-the-local-tools)
or [single-host setup](deployment.md). The base workflow needs no GitHub
credentials. Publishing [draft PRs](draft-pr.md) is optional.

## Compatibility on 14 December 2026

These results describe the original test run. For the current release and
its bundled MCP hooks, see [runtime setup](runtime.md).

| Component | Configuration exercised |
| --- | --- |
| Source | The project was named `ansi-linear` 0.1.0 at the [tested revision](https://github.com/rlouf/ansi-coworker/blob/d5db166e69319640e6142d7e38faf86d16a8e0e9/pyproject.toml). |
| Runtime | [ansi v0.10.0](https://github.com/rlouf/ansi/releases/tag/v0.10.0) with its matching runtime and shell guest. Python SDK pinned to `487cfbd4` in the [tested lockfile](https://github.com/rlouf/ansi-coworker/blob/d5db166e69319640e6142d7e38faf86d16a8e0e9/uv.lock). |
| Clean clone | Debian 13 x86-64, Python 3.12.14, uv 0.13.9, Git 2.56.1, Bubblewrap 0.12.0. Local APIs, real listener, journal, Git and isolated tests. |
| Hosted installation | Ubuntu 24.04 x86-64, systemd, Caddy 2.10.2 with local TLS, QEMU/KVM, a local Linux guest boot fix and the Ubuntu Bubblewrap profile. |
| Optional integrations | The read plugins required a separate build with MCP hooks. No live MCP accounts, GitHub publication or draft CI are part of this test. |

## Observed results

The following three reports were generated on 14 December from a
[clean checkout of d5db166](https://github.com/rlouf/ansi-coworker/tree/d5db166e69319640e6142d7e38faf86d16a8e0e9)
with a fresh home. Counts overlap across profiles. These are individual
loopback observations. They exclude public network and provider latency.

| Exercise | Result |
| --- | --- |
| [Offline suite](evidence/offline.json) | 92 passed. With ansi stopped, the receiver returned HTTP 200 in 8.01 ms. The first thought reached the API fixture in 8.45 ms. |
| [Conversation](evidence/walkthrough.json) | The mention and follow-up received one answer each in the same thread, in 481 and 83 ms. No issue or repository writes. |
| [Delegate and resume](../tests/live/walkthrough.py) | A question arrived in 188 ms. While waiting, a human edited the brief. Both processes restarted. Three deliveries of the decision, including one repeated ID, produced one resume, one worker job and one private patch. The reply took 1,620 ms from acceptance. |
| Review | The decision and human edit survived. The fixture recorded only the expected status transitions to In Progress and In Review, with no change of assignee. The label cleared. Original and proposed tests passed. The two-file patch matched its digest and passed `git apply --check`. |
| [Runtime suite](evidence/runtime.json) | 45 passed. Stopping a parked task twice and answering late produced one stop confirmation in 471 ms, no continuation and no late board edits. A separate model outage exhausted three attempts. Three deliveries of that request produced one actionable error after recovery, 28.20 s from acceptance. |
| [Interrupted write](../tests/live/test_delivery.py) | A lost acknowledgement and mismatched author left one unresolved write. A targeted retry after restoring the correct identity confirmed the original activity without a second create. |
| Idle | The receiver sent zero HTTP requests in two simulated one-hour windows and two measured windows of 1.21 s and 1.14 s. Between windows it refreshed once, retried a rate-limited thought and sent one response. |

The conversation, Stop and outage checks ended with zero pending or
unresolved effects. The API fixture saw no extra or missing replies for
those prompts. A separate run of the foreground guide left the question
parked for 60.02 seconds starting at 13:21:23 UTC. The fixture counted no additional board reads,
description edits, activities, token changes or model turns in that interval.
The decision resumed once, the patch applied cleanly in a dry run and
uninstall revoked the synthetic grant.

### Hosted installation

The release archive lacks Git metadata. Passing it as `--sample-repo`
cannot resolve a base commit. [Stage the installed revision](deployment.md#choose-the-workflow)
once to provide a service-owned bare repository. The test checks both
the dry run and application against the full commit ID.

The [first service run](https://github.com/rlouf/ansi-coworker/actions/runs/49295767752)
resumed after a cold restart but failed before patch delivery. Reproducing
the fixed Python import under the original runtime mount restrictions
[showed a read-only namespace limit](https://github.com/rlouf/ansi-coworker/actions/runs/49296343752).
The optional [unit override](../deploy/packing.conf) lets Bubblewrap
restrict nested namespaces in its own sandbox. The host account remains
unprivileged.

The [rerun at f49273a](https://github.com/rlouf/ansi-coworker/actions/runs/49296618489)
passed both jobs. The guest ran the mounted wait and resume commands.
The installed services accepted a mention while ansi was down, preserved
the edited brief across a cold restart, tested the change in Bubblewrap
and delivered one patch after a duplicate reply. The patch digest and
applicability checks passed. The test disabled the services and confirmed
that uninstall revoked access. The workflow scanned the tracked files and
sanitized reports with Gitleaks. Both scans passed.

## Repeat the checks

Use a fresh clone at the revision under review. To reproduce the fixed
service run, start with the following commit.

```sh
git clone https://github.com/rlouf/ansi-coworker.git
cd ansi-coworker
git checkout --detach f49273a1c939adcebfb93e531e2b63801b759ffa
```

Follow the [tool setup](quickstart.md#install-the-local-tools).

```sh
git rev-parse --verify HEAD
git status --porcelain
make test-setup
make check-docs
make test-offline
make walkthrough
make test-runtime
```

On a KVM host also run `make test-vm`. Inspect the guest and installed
service steps in the [workflow](../.github/workflows/regression.yml).
A skipped step provides no test evidence. The destructive service drill
is restricted to a disposable GitHub-hosted runner.

### Live checks still open

Use a disposable app, test project and approved model. Keep the end
user in Linear for the whole conversation. The operator handles service
restarts, fault injection, diagnostics and teardown separately.

1. Follow [mention and delegation](quickstart.md#ask-without-changing-the-issue).
   Verify the real picker, assignee, thread and activity identities.
   [Edit the brief](verification.md#verify-the-work-log-in-a-disposable-team)
   during a wait, restart, then answer later. Check [private file access](verification.md#verify-the-patch-with-a-test-team)
   and the review transition.
2. [Stop](linear.md#stop-a-thread-or-revoke-access) another parked task
   and check that a late reply cannot mutate it. For a fresh task use a
   disposable model endpoint that can return 503 after the readiness probe.
   Restore the model after retries end. Expect one useful error. Leave
   healthy deployments untouched.
3. Request one freshly signed redelivery if the provider supports it.
   [Reconcile](deployment.md#recover-one-missed-delivery) any uncertainty
   before retries. Compare [local receipts](verification.md#collect-delivery-receipts)
   with actual delivery and issue history. During a timed quiet interval
   count outgoing requests using private network telemetry. Separate
   refreshes and delivery retries from issue or comment queries.
4. Record the revision, component versions, UTC interval, HTTP and
   response timings, visible counts, duplicates, missing effects, held
   writes and any step needing extra help. Mark unavailable checks untested.
   For a defect include the minimal steps, expected and actual outcome,
   impact, fix and retest. Share only redacted results. Exercise
   [publishing and CI](verification.md#verify-publishing-in-a-disposable-repository)
   only when enabled.

## Limits and removal

One host serves one installation and team. The worker supports the
packing-list sample. Prolonged receiver outages can outlast provider
retries. There is no background issue scan. An external write already
sent when someone presses Stop can still take effect. Check the target
before releasing a held operation.

For a foreground run, stop both processes and run `ansi-coworker uninstall`
with the original receiver environment. For services, follow
[disconnect and retirement](deployment.md#disconnect-and-retire-the-test-host).
Verify revocation in Linear, remove the public route and test credentials,
then retire the isolated data and backups. `make reset` only resets the demo.

## Publication

The [release workflow](../.github/workflows/release.yml) builds and tests
the native Linux ARM64, Linux x86-64 and Apple Silicon archives from the version tag before publishing them with the installer
and SHA-256 checksums. The [Homebrew tap](https://github.com/rlouf/homebrew-tap)
tests the Apple Silicon formula before updating it.
