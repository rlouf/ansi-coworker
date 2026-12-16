# Run ansi-coworker on one Linux host

Use this setup for one Linear app, one team and one ansi journal. A signed
request reaches the receiver through Caddy. The receiver commits it to SQLite
and wakes the local listener. If ansi is down, the receiver still acknowledges
new work. When the runtime starts, the listener drains the queue and resumes
parked questions. A receiver outage has a [different recovery path](#recover-one-missed-delivery).

## Choose the host

The CLI is `ansi-coworker`. The systemd units, service account, journal
namespace and deployment directories keep the `ansi-linear` name so an
upgrade continues to use the same credentials, workspace and pending work.

For per-user boot startup on an existing machine, see [Always on](setup.md#linux-startup).

Use a dedicated **Ubuntu 24.04 ARM64 or x86-64** machine with systemd, working KVM,
outbound HTTPS, synchronized time, persistent encrypted local disk and a
stable public DNS name. Allow inbound TCP 443 to Caddy and restrict SSH to
administrators. Keep all other application ports closed, including 8787.
Use TLS-ALPN-01 on 443 for automatic certificates. Avoid shared hosts
and network filesystems. Keep enough free space for the VM, journal, queue
and a cold copy.

| Resource | Owner and contents |
| --- | --- |
| `/opt/ansi-linear/releases/<commit>` and `current` | Root owns the reviewed code, Python environment, binaries and boot files. `current` selects the release. |
| `/opt/ansi-linear/work/live` | Fixed, root-owned project with the sample reference. The VM mounts its parent `work/`, which must contain only `live/`. Keep host executables, secrets and persistent data outside it. |
| `/var/lib/ansi-linear/state` | Private receiver store, delivery IDs, questions, pending operations, locks and rotating OAuth tokens. |
| `/var/lib/ansi-linear/profile/.ansi` | Dedicated model profile, installed plugin, revisions and ansi journal. |
| `/run/ansi-linear` | Runtime-owned 0700 directory for the private 9P Unix socket. Recreated on boot. |
| `/etc/ansi-linear` | Root-only systemd environment files. The service manager reads them. |

The non-login `ansi-linear` account runs both trusted processes because the
listener and writer share one private store. Only the runtime service gets
the KVM group and model environment. Only the receiver service gets the
Linear client and signing secrets. Its service cannot see the runtime
profile. **Both host processes can read tokens in SQLite.** Treat the
listener and installed plugins as trusted code. Caddy runs under its own
`caddy` account. It needs no application credentials. The VM gets no host
credentials or socket. The model still sees authorized issue content.

This baseline installs the listener and supports delegated work on the
read-only sample. Start without [optional MCP reads](linear.md#choose-data-sources)
or [GitHub publishing](draft-pr.md). Those need their own credentials,
sandbox setup and an explicit review of the plugin allowlist. The pinned
release includes [MCP call hooks](runtime.md#verify-mcp-call-hooks).

## Install a reviewed release

Start in a checkout at the exact commit you have reviewed. Use a regular
administrator account with sudo, Git, Make and
[uv 0.13.9](https://docs.astral.sh/uv/getting-started/installation/).
The build consumes committed files only. Review [the listener](../plugins/liaison-listener/plugin.yaml)
and [the install script](../deploy/install-host) before running them.

```sh
sudo apt-get update
qemu=qemu-system-x86
if [ "$(uname -m)" = aarch64 ]; then qemu=qemu-system-arm; fi
sudo apt-get install -y --no-install-recommends git make ca-certificates python3 "$qemu" ipxe-qemu util-linux
test -c /dev/kvm
timedatectl show -p NTPSynchronized
uv --version
base=/opt/ansi-linear
release=$base/releases/$(git rev-parse --verify HEAD)
sudo install -d -m 0755 "$base/releases"
sudo mkdir "$release"
sudo chown "$(id -un)" "$release"
deploy/build-release
sudo chown -R root:root "$release"
sudo "$release/deploy/install-host"
admin=$base/current/deploy/as-host
```

Stop on any error. The [build](../deploy/build-release) uses the system
Python 3.12 and `uv.lock`, installs a non-editable wheel, verifies the
ansi v0.11.0 release archive and extracts its matching [Linux boot files](runtime.md#linux-guest-boot).
The installer verifies the units and runs the following trusted plugin
installation once. It leaves both services stopped.

```sh
sudo "$admin" local ansi plugins install "$base/current/plugins/liaison-listener" --no-connect
```

Use `admin=/opt/ansi-linear/current/deploy/as-host` again after logging in.
This helper runs a command as the service user with a clean environment
in the fixed project. `local` loads only common paths. `receiver` or
`runtime` also loads that service's environment. Keep sudo access to it
restricted to trusted administrators.

### Configure the app and model

1. [Register the Linear app](linear.md#register-the-app) with your hostname,
   exact callback and webhook URLs and [app webhook events](quickstart.md#register-the-app).
   Use the already installed `/etc/ansi-linear/receiver.env`
   in place of the interactive guide's shell file. Run
   `sudoedit /etc/ansi-linear/receiver.env` and fill in the required values
   from [the template](../config/linear.env.example). Use the actual team
   and human UUIDs. Leave optional GitHub settings empty. Use literal
   `KEY=value` lines. systemd does not execute shell substitutions.
2. Run `sudoedit /etc/ansi-linear/runtime.env`. Keep both pinned boot paths.
   Add the model key as a literal environment assignment, for example
   `ANTHROPIC_API_KEY` for the profile below. Never put the key on a command
   line. Choose a provider approved to receive your team's issue content.
3. On this fresh profile, install the [example model configuration](../config/models.toml.example)
   from the reviewed checkout. Adjust the model ID to one available to you.

```sh
sudo install -m 0600 -o ansi-linear -g ansi-linear config/models.toml.example /var/lib/ansi-linear/profile/.ansi/models.toml
sudo "$admin" receiver preflight receiver
sudo "$admin" runtime preflight runtime --probe-model
```

Expect `receiver checks passed` with an authorization reminder, then
`runtime checks passed`. The [checks](../deploy/preflight.py) cover private
paths, at least 1 GiB free, app binding, QEMU, KVM access, the paired CLI,
reviewed manifest, Unix-only workspace, model and `ansi doctor`.
`--probe-model` calls `ansi models doctor --json liaison` and can incur a
small provider charge. Run `sudo "$admin" runtime ansi doctor` or
`sudo "$admin" runtime ansi models doctor liaison` privately for details.
Only the runtime needs a working model. A failed runtime check leaves
the receiver independent.

### Configure HTTPS and authorize

Install Caddy 2 with its packaged systemd service on this dedicated host.
The [official Debian/Ubuntu packages](https://caddyserver.com/docs/install#debian-ubuntu-raspbian)
supply the separate user. Use the [Caddyfile](../deploy/Caddyfile) as the
whole configuration on a fresh instance. Replace `ansi.example.org` with
your DNS name. The admin API is disabled, so use restart to apply changes.

```sh
sudo install -m 0644 deploy/Caddyfile /etc/caddy/Caddyfile
sudoedit /etc/caddy/Caddyfile
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl enable caddy
sudo systemctl restart caddy
```

For the [foreground quickstart](quickstart.md#authorize-and-start), return
to terminal A now. For a systemd installation, start the receiver and
generate its authorization link.

```sh
sudo systemctl enable --now ansi-linear-receiver
sudo "$admin" receiver ansi-coworker authorize
```

Open the single-use link privately within ten minutes as a Linear admin.
Grant only the test team. Expect `Installed` in the browser. The callback
verifies the viewer, organization and team. On subsequent checks, the
stored client and team must match. You can also pin the known UUIDs
`LINEAR_ORGANIZATION_ID` and `LINEAR_APP_USER_ID` in `receiver.env`.

### Choose the workflow

For mentions alone skip to [start the runtime](#start-the-runtime).
For delegations, choose **one** of the following mappings before starting
the runtime. [Check both started statuses and the optional input label](linear.md#enable-delegated-board-updates).
Briefly stop the receiver for its exclusive writer lock. Run `--apply`
only after confirming the preview. Each apply replaces the last mapping.

**Board updates only** use the team's status names and label.

```sh
sudo systemctl stop ansi-linear-receiver
sudo "$admin" receiver ansi-coworker workflow --dry-run --needs-input "Needs input"
sudo "$admin" receiver ansi-coworker workflow --apply --needs-input "Needs input"
sudo systemctl start ansi-linear-receiver
```

**Private patches** also enable the Work log and file uploads for
delegations in a dedicated test project. The installed archive has no
Git metadata. From the same clean, reviewed checkout, run
[stage-sample](../deploy/stage-sample) once. It copies one commit into a
new service-owned bare repository outside the VM. It keeps no remote.
Use a checkout containing only public material. The receiver snapshots
the three sample files at configuration time.

Staging also installs a [runtime unit override](../deploy/packing.conf)
for the listener. Bubblewrap must lower the namespace limit **inside its
own user namespace** to prevent the proposed code from creating more.
The override leaves `/proc/sys/user` mounted read-write under
`ProtectKernelTunables`. The unprivileged account still cannot write the
host limit. Keep `--disable-userns` and the rest of the service protections.

Install the prerequisites and check Ubuntu's namespace setting.

```sh
sudo apt-get install -y --no-install-recommends bubblewrap apparmor-profiles
sysctl -n kernel.apparmor_restrict_unprivileged_userns
```

If it prints `1`, review the [Bubblewrap profile](quickstart.md#install-the-local-tools)
with the host administrator. On a fresh Ubuntu 24.04 host without a profile
for `bwrap`, install the distribution's profile and load it for this boot.
Keep the system restrictions in place.

```sh
profile=/usr/share/apparmor/extra-profiles/bwrap-userns-restrict
sudo install -m 0644 "$profile" /etc/apparmor.d/bwrap-userns-restrict
sudo apparmor_parser --add /etc/apparmor.d/bwrap-userns-restrict
```

Use the test project's **Copy ID** value for `project`. Adapt the state
and label names to your team before previewing.

```sh
deploy/stage-sample
project=REPLACE_WITH_PROJECT_UUID
commit=$(git rev-parse --verify HEAD)
map_sample() {
  sudo "$admin" receiver ansi-coworker workflow "$1" \
    --in-progress "In Progress" --in-review "In Review" \
    --needs-input "Needs input" --work-log --sample-project "$project" \
    --sample-repo /var/lib/ansi-linear/sample.git --sample-base "$commit"
}
sudo systemctl stop ansi-linear-receiver
map_sample --dry-run
```

If the probe fails, restart the receiver on its previous mapping while
investigating. Confirm the team, project and full commit, then apply the
same options.

```sh
map_sample --apply
sudo systemctl start ansi-linear-receiver
```

### Start the runtime

Check readiness after the listener connects.

```sh
sudo systemctl enable --now ansi-linear-runtime
sudo "$admin" receiver preflight running
sudo "$admin" local ansi-coworker health
sudo "$admin" local ansi runtime status --json
```

Expect `running checks passed`, `access: enabled`, `listener.status: connected`,
no alerts, and a socket under `/run/ansi-linear/`. The units start
`ansi-coworker serve --port 8787` and `ansi runtime serve` separately.
There is no public readiness, administration or 9P route.


## Test loss of service

Do this on a disposable deployment. From outside the host, verify the HTTPS
certificate and try `/health`, `/authorize`, `/9p`, `/admin` and a GET of
`/webhooks/linear`. Expect 404 on each. An unsigned POST should return 401.
Check `sudo ss -lntp` on the host. The receiver must bind only to
`127.0.0.1:8787`. Confirm a connection to that port from outside fails.
Use `sudo -u caddy test ! -r /var/lib/ansi-linear/state/bridge.sqlite`
and the same test for `/etc/ansi-linear/receiver.env`. Both should succeed.

1. With the workflow enabled, [delegate the JSON export brief](linear.md#answer-a-question-after-a-restart).
   Wait for ansi's question and confirm `work.parked` is one. Record the
   thread and the host boot ID from `cat /proc/sys/kernel/random/boot_id`.
2. Disconnect the SSH session, reconnect and check `systemctl is-active
   ansi-linear-receiver ansi-linear-runtime`. Reboot the **test host**.
   After reconnecting, confirm a changed boot ID, both units active,
   `preflight running` green and the same unanswered question.
3. Run `sudo systemctl stop ansi-linear-runtime`. Send a new [mention](linear.md#ask-and-follow-up)
   on a second issue. Expect HTTP 200 in the provider delivery history
   and one acknowledgement in the thread. Check `work.pending_inbox`.
   The local health command should report a stopped listener and exit 1.
4. Run `sudo systemctl start ansi-linear-runtime`. Check that the second
   thread gets one answer and the first stays parked. Reply in the first
   thread. Expect a single continuation, no duplicate question and
   `work.parked` back to zero.

The [hosted drill](../tests/live/host_services.py) uses a fresh runner,
a real guest, systemd and loopback TLS with synthetic Linear and model
responses. It stops both units, checks an offline copy, sends a new
mention with the runtime down and tests a duplicate reply after recovery.
It also runs the sandbox from the runtime listener, checks a private patch
against the original sample, and revokes the test grant. Keep the reboot,
external reachability and real provider checks in the operator acceptance test.

## Monitor without polling Linear

Run `sudo "$admin" local ansi-coworker health` in your host monitor and on
startup. Page outside Linear on exit 1, an inactive service, a failing TLS
check, low disk or failed provider deliveries. Track receipt to HTTP 200
(under five seconds) and time to the first acknowledgement (under ten
seconds) using the provider delivery record and the matching activity.
Use [the report](linear.md#check-a-quiet-thread) to watch inbox depth,
oldest outbound age, held operations, growing journal lag, latest listener
activity, terminal failures and unanswered decisions. A parked question
or an idle listener alone requires no restart. Alert on changes and
sustained backlog. This reads local state and the Unix socket only.

```sh
sudo journalctl --namespace=ansi-linear --since "15 minutes ago"
sudo systemctl status ansi-linear-receiver ansi-linear-runtime
```

Keep logs private. The [namespace](../deploy/journald@ansi-linear.conf)
rotates daily or at 10 MiB with a seven-day, 100 MiB budget. Rotation
limits apply to archived files. The proxy discards request and error
details because OAuth codes can appear even on upstream errors. Keep
access logs, request recording, shell tracing and verbose debug output
off. Share only redacted status, durations and opaque IDs. Remove URLs,
headers, tokens, prompts, issue text and tool output from incident reports.
History and deduplication keys in the databases persist until retirement.
Do not prune queue rows or the journal to free space.

## Recover one missed delivery

**If the runtime was down**, start it with the original profile and store.
Wait for the local queue to drain. Do not send a second prompt to force it.

**If the public receiver was down**, Linear retries only for a finite
period. Restore DNS, TLS, system time and the receiver first. Check Linear's
webhook settings for disabled delivery, failures and the affected time
range. Record the delivery ID, session and action for each affected issue.
Use the exact `Linear-Delivery` value in the following command.

```sh
sudo "$admin" local ansi-coworker health --delivery "$linear_delivery_id"
```

- **Found** — Follow the recorded turn and operation IDs. A queued write
  will drain automatically. For a held operation, inspect the target
  thread and the exact operation, then [request a recheck](linear.md#recheck-one-operation).
  This preserves the existing write evidence and starts no new model turn.

  ```sh
  sudo "$admin" local ansi-coworker deliveries
  sudo "$admin" local ansi-coworker deliveries "$operation_id"
  sudo "$admin" local ansi-coworker deliveries "$operation_id" --retry
  ```

  Use `--confirm-absent` only for a held `activity not found` after checking
  that access is valid and the original activity was never accepted.
  Delayed visibility is possible. Leave ambiguous writes held.
- **No trace** — Check provider history and the actual thread before taking
  action. An ignored event or an older delivery can also lack a trace.
  If Linear offers a fresh signed redelivery, request just that delivery.
  Never re-sign a saved payload, relax the timestamp window or inject a row.
  If retries ended without a receipt and redelivery is unavailable, have
  the authorized human resend the missed prompt in the original active
  session. For a missed creation, use a fresh mention or a new handoff
  after checking the current delegation. For a missed stop or revocation,
  suspend work and verify permissions before allowing further delivery.
  A stale backup cannot reconstruct actions the host never received.

## Back up and inspect an offline restore

Plan a maintenance window, pause ingress and let in-flight writes settle.
Use an encrypted private volume mounted at `/srv/ansi-linear-backups`,
with its top directory owned by `ansi-linear` and mode 0700. Keep an
encrypted copy off-host. Record the release SHA and back up the root-only
environment files and proxy config separately in a secret store.
Take a cold backup before upgrades and on the team's recovery schedule.

```sh
vault=/srv/ansi-linear-backups
stamp=$(date -u +%Y%m%dT%H%M%SZ)
sudo systemctl stop ansi-linear-runtime ansi-linear-receiver
sudo "$admin" local snapshot backup "$vault/$stamp"
sudo "$admin" local snapshot inspect "$vault/$stamp"
sudo systemctl start ansi-linear-receiver ansi-linear-runtime
```

The [backup tool](../deploy/snapshot.py) takes exclusive locks and uses
SQLite backup for the receiver and journal, including committed WAL pages.
It includes the ansi profile and revisions, excluding process metadata,
transient locks and caches. Inspect the result before relying on it.
Use a fresh destination every time. Review provider failures during
the interruption. Limit access like a production credential. For example,
retain seven daily copies and four weekly copies, then expire their keys.

On an isolated disposable machine with egress disabled, use the matching
release and service identity. Leave both services disabled and the proxy
disconnected. Copy the backup under a private directory and verify its
provenance independently. The SHA-256 manifest detects accidental changes.
It does not authenticate the source.

```sh
sudo "$admin" local snapshot restore "$vault/$stamp" "$vault/inspection-$stamp"
sudo "$admin" local snapshot inspect "$vault/inspection-$stamp"
```

Expect `delivery` to be `disabled`. Check `parked`, `pending_inbox`,
`pending_outbox`, `held`, `uncertain` and `checkpoint` against the original.
Inspection reads the databases offline without contacting any runtime or
provider. The `state/RESTORE_PENDING` marker blocks both units and the
receiver's CLI. Leave it in place on every inspection copy.

**To recover the primary**, fence off the old machine first. Disable both
units and ingress. Match the release and project files, compare provider
history since the snapshot and reconcile any writes that may have landed.
Check revocations and rotated credentials. If there is a gap you cannot
reconcile, keep delivery disabled and start a fresh installation for new
work. A stale snapshot can lack successful sends as well as stops.

Restore to a new directory on the same filesystem. Move the old `state`
and `profile` aside together. Put the restored pair at their original
paths under `/var/lib/ansi-linear` with the service UID and mode 0700.
Restore the reviewed environment files separately. Only after resolving
the gap, remove `/var/lib/ansi-linear/state/RESTORE_PENDING` on the single
chosen primary. Recheck both preflights, start the receiver, reauthorize
if needed, then start the runtime. Check the cursor and outstanding
operations before reopening ingress. If authorization needs a browser
callback, allow just that route during recovery.


## Upgrade, rotate or roll back

1. Build the new commit into its own empty release directory using the
   build commands above, ending with `chown`. Keep the current release.
   Review the diff, schema changes, plugin manifest and boot requirements.
2. Pause ingress, stop the units and take a verified cold backup. Leave
   the units stopped. Record `readlink /opt/ansi-linear/current` and
   preserve the previous root-owned unit files, environment and workspace.
   Keep the canonical `work/live` path stable.
3. Switch the deployment as root with `base` and `release` set as above.
   Run the next block only while both units are stopped.

```sh
sudo mv -T "$base/work/live" "$base/work-before-$(basename "$release")"
sudo cp -a "$release/live" "$base/work/live"
sudo ln -s "$release" "$base/current.next"
sudo mv -Tf "$base/current.next" "$base/current"
sudo install -m 0644 "$release"/deploy/*.service /etc/systemd/system/
sudo install -m 0644 "$release/deploy/journald@ansi-linear.conf" /etc/systemd/
sudo systemctl daemon-reload
sudo "$admin" local ansi plugins remove liaison-listener
sudo "$admin" local ansi plugins install "$release/plugins/liaison-listener" --no-connect
```

4. Merge reviewed environment changes without overwriting secrets. Repeat
   both preflights, start the services and check readiness, outstanding
   writes and a disposable thread. Review missed deliveries before declaring
   the upgrade complete. Repeat the checks after kernel or QEMU upgrades.
5. For rollback, stop both services and point `current` back to the recorded
   release. Restore its workspace, manifests, units and environment, reload
   systemd and repeat preflight. If migrations are incompatible, follow
   [paired recovery](#back-up-and-inspect-an-offline-restore) with the
   pre-upgrade copy. Never run old code over an unknown schema or undo
   an OAuth rotation by silently replacing the database.

Rotate the signing secret and client secret in Linear and the matching
`receiver.env` entries during a coordinated window. Restart the receiver
and verify a new signed delivery. Reauthorize after revocation or if the
grant is invalid. The writer normally rotates refresh tokens itself.
Rotate a provider key in `runtime.env`, run the model probe, restart the
runtime and retire the old key. Revoke compromised credentials immediately
and check access before restoring delivery. Retire obsolete secret backups.

## Disconnect and retire the test host

For a temporary pause, stop just the runtime. To disconnect permanently,
disable the provider webhook and remove the public route. Stop both units,
then revoke the grant while the original credentials are still present.

```sh
sudo systemctl disable --now ansi-linear-runtime ansi-linear-receiver
sudo "$admin" receiver ansi-coworker uninstall
```

Confirm removal in Linear's integrations settings. If local revocation
fails, revoke in Linear directly. Remove app team access, optional GitHub
webhooks and tokens, and dedicated model credentials. Remove the units,
the optional `ansi-linear-runtime.service.d/packing.conf` override,
journal namespace configuration and dedicated proxy configuration, reload
systemd and retire DNS. If the Bubblewrap profile was added solely for
this host, retire it with the host. Retain required audit records securely.

For a **disposable installation only**, verify the hostname, mount points,
revocation and inactive units before deleting anything. Remove the paired
`/var/lib/ansi-linear` directory, `/etc/ansi-linear`, the dedicated
`/opt/ansi-linear` tree and service account. Expire the isolated journal
and encrypted backup keys under the team's retention policy. Never reuse
test credentials or restore just the journal into another team.
`make reset` in a development checkout resets only the offline exercise.
It cannot purge a live installation.
