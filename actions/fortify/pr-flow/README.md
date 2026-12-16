# Fortify PR flow

Use this composite action for changelog checks and reviewed PR merges. It does
not promote branches, freeze merges during releases, publish releases, or sync
release branches back into development branches.

## Branch inputs

Omit both `dev-branches` and `release-branches` to develop and release from the
repository's default branch. For separate branches, pass names (`develop`,
`main`) or paired patterns (`dev/*`, `rel/*`). Use comma- or newline-separated
lists for multiple pairs. A `*` matches across `/`; paired patterns can use one
wildcard each. Use exact names if some historical branches should be excluded.

Run `operation: check-config` to verify the layout without changing the repo.
It rejects patterns that match no branch, overlapping dev/release branches,
and open release-please PRs targeting an unconfigured branch. It warns if a
dev branch has no release counterpart or names suggest a separate branch
layout. These hints do not change the configuration. Use the same branch
inputs in every caller.

## Operations

| Operation | Usage |
|---|---|
| `check-pr` | On `pull_request` opened, edited, synchronized, or reopened. Previews the merge for open PRs, scans for overrides for release-please PRs, and reports override changes on merged PR edits when GitHub emits the event. |
| `pr-message` | Preview a PR's exact commit message and merge method without running an override scan. |
| `merge-pr` | From a trusted default-branch workflow on `issue_comment` or `workflow_dispatch`. Requires write access, current-head approval or a `<!-- pr-reviewed: <full head SHA> -->` comment by a collaborator with write access, and passing PR workflows. `/merge force` is admin-only and reports any overridden review or workflow failures. |
| `check-commits` | On development-branch `push`, check first-parent commits for valid messages. Supply `range` for a manual scan. |
| `scan-overrides` | Scan the history ending at `ref` since the nearest reachable tag matching `tag-pattern` (or all reachable history if none). Use as a gate in the repository's release workflow. |
| `feature-changelog` | Supply `head` and optionally `base` to propose a changelog block from feature branch commits, excluding incoming merge commits. Review the proposal before using it. |

Development PRs require one nonempty fenced `changelog` block with one
conventional commit entry per line. Use `ci:`, `chore:`, or similar for changes
that should not appear in release notes. The action squash-merges these PRs
with the entries as the commit body. For feature PRs the block is optional;
otherwise the PR description becomes the body. PRs bringing development
commits into feature branches use a merge commit to retain ancestry.
`/merge` refuses release-please PRs and direct PRs to dedicated release
branches. Use the repository's own release process for those.

## Consumer workflows

Pin actions to reviewed commit SHAs. The action requires `python3`, `gh`, and
`git` (available on Ubuntu GitHub-hosted runners). It does not need a checkout.
When it needs history it uses a bare clone, never executing PR code.

```yaml
# .github/workflows/pr-changelog-check.yml
name: PR changelog check
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
permissions:
  contents: read
  pull-requests: read
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: fortify/shared-github/actions/fortify/pr-flow@<reviewed-sha>
        with:
          operation: check-pr
```

```yaml
# .github/workflows/pr-merge.yml
name: PR merge
on:
  issue_comment:
    types: [created]
  workflow_dispatch:
    inputs:
      pr:
        description: PR number
        required: true
permissions:
  contents: read
jobs:
  merge:
    if: >-
      github.ref == format('refs/heads/{0}', github.event.repository.default_branch) &&
      (github.event_name == 'workflow_dispatch' ||
       (github.event.issue.pull_request && startsWith(github.event.comment.body, '/merge')))
    concurrency:
      group: pr-merge-${{ inputs.pr || github.event.issue.number }}
      cancel-in-progress: false
    runs-on: ubuntu-latest
    steps:
      - id: app
        uses: fortify/shared-github/actions/3rdparty/actions/create-github-app-token/v3@<reviewed-sha>
        with:
          client-id: ${{ vars.PR_FLOW_APP_CLIENT_ID }}
          private-key: ${{ secrets.PR_FLOW_APP_PRIVATE_KEY }}
      - uses: fortify/shared-github/actions/fortify/pr-flow@<reviewed-sha>
        with:
          operation: merge-pr
          pr: ${{ inputs.pr }}
          github-token: ${{ steps.app.outputs.token }}
```

`merge-pr` checks all observed PR workflow runs plus the filenames in
`required-workflows` (by default `pr-changelog-check.yml`). List other checks
that must run explicitly, so a missing run fails closed. Keep GitHub rulesets
for requirements not enforced by this action. Avoid giving the App global
bypass unless needed by the repository's own policies.

The merge uses a GitHub App so pushes can trigger downstream workflows. Give
the App repository **Contents**, **Pull requests** and **Issues** read/write,
**Actions** read (to inspect workflow runs) and the default **Metadata** read.
Do not grant **Actions** write. Start without **Workflows** write and verify
workflow-file merges in the target setup before deciding whether it is needed.
Install only on selected repositories and scope secret access to those
repositories. The client ID is not a secret. Do not expose the private key to
PR workflows or run unreviewed code in the merge job.

Run the unit tests from the repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s actions/fortify/pr-flow/tests
```
