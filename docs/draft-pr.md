# Review a draft PR from Linear

Use a disposable GitHub repository and a dedicated Linear test project.
After the empty-list decision, ansi checks the packing-list change locally,
publishes two files on a new branch and opens a draft pull request. The
issue stays In Progress until a signed check succeeds for that revision.
Reviewers can request another change in the original Linear thread.

This is optional. [Private Linear patches](linear.md#deliver-a-tested-patch)
remain the default and need no GitHub credentials. Enabling draft PRs
selects GitHub as the destination for new sample changes in that project.
The human controls merging and releases.

## Prepare a disposable repository

1. [Install the receiver and runtime](linear.md#set-up-the-host), connect
   the Linear app, and check the [sample worker prerequisites](linear.md#configure-the-project).
   Choose a project used only for the packing-list exercise.
2. As the repository administrator, create a **new empty test repository**
   that supports draft PRs. Keep it free of production code, secrets,
   privileged workflows, self-hosted runners and deployment integrations.
   Review the sample files before publishing them. The generated code
   and tests will be visible to repository readers and run on CI.
3. Put the three files from [the original sample](../examples/packing-list)
   and the [example check](../config/packing-ci.yml) on its default branch.
   From the ansi-coworker checkout, point `sample` at a local clone of that
   empty repository. Use your own Git credentials for the initial commit.

```sh
sample=/absolute/path/to/disposable-clone
mkdir -p "$sample/examples/packing-list" "$sample/.github/workflows"
cp examples/packing-list/packlist.py examples/packing-list/test_packlist.py \
  examples/packing-list/TASK.md "$sample/examples/packing-list/"
cp config/packing-ci.yml "$sample/.github/workflows/packing-ci.yml"
git -C "$sample" add examples/packing-list .github/workflows/packing-ci.yml
git -C "$sample" commit -m "Prepare the packing-list exercise"
git -C "$sample" push -u origin HEAD
```

The example uses `pull_request` on opening, reopening and synchronization.
It runs on GitHub-hosted Linux, checks out the exact head without persisting
credentials, and grants the job only `contents: read`. Keep that workflow
on the base branch. The publisher can change only `packlist.py` and
`test_json.py` under `examples/packing-list`. Never use
`pull_request_target` to execute these files.

## Configure GitHub access

Use a separate GitHub App installation token scoped to the one disposable
repository. The app needs **Contents** and **Pull requests** set to **Read
and write**, plus the implicit **Metadata** read permission. The receiver
uses the GitHub API to read the pinned branch and draft, create a branch,
commit to it and open the PR. It never requests Actions, Workflows,
administration or deployment permissions. Protect the default branch and
deny force pushes. The token grants broader access than the adapter uses.

Have an administrator add a repository [webhook](https://docs.github.com/en/webhooks/webhook-events-and-payloads#check_run)
for **Check runs**. Use `application/json`, a fresh random secret, SSL
verification and the receiver's `https://your-host/webhooks/github` URL.
[Forward the signed headers and raw body](linear.md#configure-the-optional-webhook).
With an existing feedback webhook, add **Check runs** to it. The receiver
does not read CI status through the API. A repository webhook created by
an administrator needs no extra Checks grant on the publishing token.

Only the receiver needs these settings. Put them in the private
[receiver environment](../config/linear.env.example). Supply tokens through
a secret manager or mode-0600 files outside the workspace.

```sh
ANSI_LINEAR_GITHUB_REPO=owner/disposable-repo
GITHUB_WEBHOOK_SECRET=replace_with_the_repository_webhook_secret
ANSI_LINEAR_PUBLISH_TOKEN=$(cat "$ANSI_LINEAR_STATE_DIR/publisher.token")
```

Keep the publish token out of the runtime, plugins, agents and issues.
[Installation tokens expire after one hour](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/generating-an-installation-access-token-for-a-github-app).
Refresh the secret and restart the receiver with the same state directory
before expiry. A receiver restart preserves the association with the PR.

[GitHub MCP reads](linear.md#connect-github) and [owner feedback](linear.md#watch-a-pull-request)
are independent. If you also configure the feedback subscriptions and
a separate `GITHUB_PERSONAL_ACCESS_TOKEN`, ansi watches each new draft
for that user's comments and reviews. Reply `unwatch PR #42` with the
actual number to remove that watch. The CI check still applies.

## Preview and enable

Stop the receiver. In its terminal, load the receiver environment with
`set -a`, source the file, then run `set +a`. Keep `sample` set to the
trusted clone above. Replace the project ID. The [example check](../config/packing-ci.yml)
is named `packing-list` and runs under the [GitHub Actions app](https://api.github.com/apps/github-actions)
on GitHub.com. For another CI provider, use the exact signed
`check_run.name` and numeric `check_run.app.id`.

```sh
project=REPLACE_WITH_LINEAR_PROJECT_UUID
base=$(git -C "$sample" rev-parse HEAD)
configure_sample_draft() {
  ansi-coworker workflow "$1" --sample-project "$project" \
    --sample-repo "$sample" --sample-base "$base" --work-log \
    --draft-pr --ci-check packing-list --ci-app-id 15368
}
configure_sample_draft --dry-run
```

Verify the team, project, states, repository name and numeric ID, default
branch, base SHA, check and app. The local base must be the current remote
default branch tip. Repeat any state or label overrides from the
[board setup](linear.md#enable-delegated-board-updates). Omit `--work-log`
to leave descriptions unchanged. Applying replaces the complete mapping.

```sh
configure_sample_draft --apply
ansi-coworker serve --port 8787
```

Start the [runtime in its own terminal](linear.md#authorize-and-run).
The project now authorizes publication after a verified delegation and
the human's decision. A mention, a repository URL in issue text or a
GitHub review cannot authorize it.

## Follow one change

1. In the configured project create a Todo issue with **Add JSON export to
   the packing list. Keep the existing text output. Ask me about empty
   input.** Pick ansi as delegate in the assignee picker.
2. Check the repository in the question. Reply **Use `[]` and cover café
   and 帽子**. After local tests pass, open the draft link in the thread
   or Work log. Check that the branch has the `ansi/packing-` prefix
   and only the two expected files changed.
3. A matching `check_run.completed` resumes the liaison. A successful
   check, a current draft and a delivered handoff allow In Review. Every
   other conclusion leaves the issue In Progress with a link to the
   check. The first matching terminal result settles that revision.
4. Reply **Document the flag in the CLI docstring.** The receiver
   commits to the same draft using the previous head as a precondition.
   The new revision needs its own successful check. Older and duplicate
   checks cannot advance it. Review the diff before deciding whether
   to merge.

## Recover or disable

- **No check appeared.** Inspect the workflow and GitHub's Recent Deliveries.
  Check the repository ID, app ID, check name, PR number, branch and head
  SHA. The signed payload must include the same-repository PR under
  `check_run.pull_requests`. A push-only check with an empty PR list
  cannot resolve the wait. Redeliver a missed webhook. There is no timer
  that asks GitHub whether CI finished.
- **A write timed out.** The receiver looks up the branch and draft before
  retrying. It can recover a lost commit response by checking the work ID,
  parent and changed blob hashes. If it cannot establish ownership, inspect
  the branch and PR before retrying. It never force-pushes, merges or
  reopens a closed PR.
- **The base or head moved.** Review the external changes. Use a fresh
  delegation and preview a new mapping for a new base. The last remote
  read and Linear status change are separate requests. A human edit can
  still race that final update.
- **Stop.** Use Stop in Linear to suppress queued writes and later checks.
  Requests already sent can finish. Existing branches, PRs and CI runs
  remain on GitHub for the operator to manage.
- **Return to patches.** Stop the receiver and reapply the
  [patch mapping](linear.md#configure-the-project) without `--draft-pr`,
  `--ci-check` or `--ci-app-id`. Changing the publishing policy retires
  existing sample threads. Remove the publish token from the receiver
  environment, restart it, and delegate a fresh issue.
