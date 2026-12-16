# Fortify PR flow

Comment `/merge` on a reviewed pull request to merge it once its checks pass.
On PRs **targeting a configured development branch**, the changelog check
requires a `changelog` block and previews the commit that will carry those
entries into Git history for release-please. Repository admins can use
`/merge force` to override review and workflow checks; it does not bypass the
changelog requirement, merge conflicts, or GitHub branch rules.

The PR's **base** branch determines whether a block is required. Neither the
source branch nor a `feat/` prefix affects that decision. PRs targeting a fix,
feature, or other branch outside the configured development branches can omit
the block. If present, its entries become the commit body; otherwise the PR
description is used. These PRs normally squash-merge, but PRs bringing
development commits into a non-development branch use a merge commit to retain
ancestry.

For regular PRs targeting a development branch, include exactly one nonempty
block with one conventional commit entry per line. Use `ci:`, `chore:`, or
similar for changes that should not appear in release notes. The rest of the
description can be ordinary Markdown. If the block is missing, the check
suggests entries extracted from the PR's first-parent commits; review and
consolidate the suggestion rather than accepting it blindly.

````markdown
```changelog
fix: Preserve the original output format when filtering results
docs: Clarify how to authenticate in CI
```
````

`/merge` deliberately refuses release-please PRs and PRs targeting dedicated
release branches. Keep the repository's existing release process: this
workflow does not promote or freeze branches, publish releases, or sync
release branches back into development.

## Set up the caller

Add the workflow below, then [enable the repository](#enable-a-repository)
for the shared App.

### Develop and release from `main`

If `main` is the repository's default branch, omit branch inputs. The same
setup works if the shared development/release branch has a different name and
is the repository default. Add a `push` branch filter for development branches
to enable the optional commit check after pushes and manual merges. Adjust the
example filter if the development branch has a different name.

```yaml
# .github/workflows/pr-flow.yml
name: PR flow
on:
  pull_request:
    types: [opened, edited, synchronize, reopened]
  push:
    branches: [main]
  issue_comment:
    types: [created]
  workflow_dispatch:
    inputs:
      pr:
        description: PR number
        required: true
        type: string
permissions:
  contents: read
  pull-requests: read
jobs:
  pr-flow:
    uses: fortify/shared-github/.github/workflows/reusable-pr-flow.yml@<reviewed-sha>
    with:
      pr: ${{ inputs.pr }}
    secrets:
      PR_FLOW_APP_PRIVATE_KEY: ${{ secrets.PR_FLOW_APP_PRIVATE_KEY }}
```

The caller supplies the triggers; the reusable workflow runs separate,
event-gated **Changelog check**, **Commit check**, and **Merge PR** jobs.
GitHub displays these as distinct checks (with the caller job name as a
prefix). Changelog check runs on PR events; Commit check runs on filtered push
events and validates commits on configured development branches, including
manual merges that bypass `/merge`. The merge job alone uses the private key,
and runs from the default branch on `/merge` comments or manual dispatch. The
workflow never checks out or executes PR code. Read-only checks can run on
fork PRs without App secrets, subject to the repository's fork workflow
approval settings.

`/merge` requires the requester to have write access, a current-head approving
review or `<!-- pr-reviewed: <full head SHA> -->` comment from a collaborator
with write access, and passing PR workflows. By default the reusable workflow
requires the caller filename `pr-flow.yml`. If you rename it, set
`required-workflows` to the new filename. Add any other workflows that **must**
run via that input (comma- or newline-separated filenames, including the
caller). Merge also checks other observed PR workflows unless excluded by
`ignored-workflows`; an explicitly required workflow cannot be ignored.

### Develop on `dev/v3.x`, release from `rel/v3.x`

Add the development branch to the caller's `push` filter:

```yaml
  push:
    branches: [dev/v3.x]
```

Pass both branch patterns to the reusable workflow:

```yaml
    with:
      pr: ${{ inputs.pr }}
      dev-branches: dev/v3.x
      release-branches: rel/v3.x
```

In this setup, `fix/retry` → `dev/v3.x` requires a changelog block;
`fix/retry` → `work/integration` does not. The release-please PR targeting
`rel/v3.x` belongs to the repository's release process.

For multiple supported versions, use comma- or newline-separated names or
paired patterns such as `dev/*` and `rel/*`. A `*` matches across `/`, and
paired patterns can use one wildcard each. Use exact names to exclude archived
branches. The action checks that patterns match real branches, that dev and
release branches do not overlap, and that open release-please PRs target a
configured branch. Layout warnings do not silently change your configuration.
The branch inputs are shared by both jobs; no metadata file is needed.

## Enable a repository

The [`fortify-pr-bot`](https://github.com/apps/fortify-pr-bot) App, the
`PR_FLOW_APP_CLIENT_ID` org variable, and the `PR_FLOW_APP_PRIVATE_KEY` org
secret already exist; nothing needs to be created. An org owner grants the new
repository access to them:

1. [Actions variables](https://github.com/organizations/fortify/settings/variables/actions):
   edit `PR_FLOW_APP_CLIENT_ID` and add the repository to its access list.
2. [Actions secrets](https://github.com/organizations/fortify/settings/secrets/actions):
   edit `PR_FLOW_APP_PRIVATE_KEY` and add the repository to its access list.
3. [App installation](https://github.com/organizations/fortify/settings/installations/193638888):
   under **Repository access**, add the repository. The installation is
   deliberately limited to selected repositories: anyone holding the key can
   mint tokens for every repository the App is installed on.

Or with `gh`, as an org owner:

```sh
REPO=fortify-ssc-parser-util
REPO_ID=$(gh api repos/fortify/$REPO --jq .id)
gh api -X PUT orgs/fortify/actions/variables/PR_FLOW_APP_CLIENT_ID/repositories/$REPO_ID
gh api -X PUT orgs/fortify/actions/secrets/PR_FLOW_APP_PRIVATE_KEY/repositories/$REPO_ID
gh api -X PUT user/installations/193638888/repositories/$REPO_ID
```

Without the variable or secret, the merge job fails with an empty client ID or
key; without the installation, `/merge` fails to create a token. The changelog
check needs none of these. To recreate the App or audit its setup, see
[GitHubApp.md](GitHubApp.md).

## Branch rules and repository settings

- Enable squash merges. Keep merge commits enabled if you want to bring
  development commits into other branches with `/merge`. If you require linear
  history, apply that rule only to branches that never need merge commits.
  Rebase merge is not used.
- On the default development branch (or configured dev/release branches), use
  rulesets to require PRs and block deletions and force pushes. Give admins
  an explicit bypass only if a manual recovery path is part of your policy.
  Avoid granting this App broad bypass; it normally merges through the PR and
  is subject to GitHub's rules. Configure any separate release App independently.
- Keep independent required checks and reviews in GitHub when you want them
  enforced for manual merges too. If manual merges should remain possible
  without a `changelog` block, do not mark **Changelog check** as required in
  GitHub; the bot still enforces it. If you do mark it required, use the check
  name shown by the first PR run, not the workflow filename. A review marker
  is not a GitHub approving review and does not satisfy GitHub's review rule.
- When a bot merge is blocked despite passing workflow checks, inspect the
  PR's merge box and the repository's Rules settings for requirements such as
  approvals, required checks, signed commits, or allowed merge methods.
  `check-config` checks branch layout, not rulesets or bypass permissions.

## Optional operations for custom workflows

The reusable workflow calls `check-pr`, `check-commits`, and `merge-pr`. Use
the composite action directly when you need a manual diagnostic or a step in
your existing release workflow. Pin both the workflow and action to reviewed
commit SHAs. The composite action requires `python3`, `gh`, and `git` and does
not need a checkout: history operations use a bare clone. Supply the same
branch inputs if the repository uses separate development and release branches.

| `operation` | When and how to use it |
|---|---|
| `check-pr` | PR check used by the reusable workflow. Previews ordinary merges, suggests changelog entries when a development-target PR is missing its block, scans for overrides for release-please PRs, and reports override changes on merged PR edits if GitHub emits the event. |
| `merge-pr` | Trusted default-branch merge job used by the reusable workflow. If calling it directly, supply an App `github-token` and set `required-workflows` if your PR workflow isn't named `pr-flow.yml`. |
| `check-config` | Run on `workflow_dispatch` when onboarding or renaming branches. Pass the proposed `dev-branches` and `release-branches` to validate the layout without changing the repo. |
| `check-commits` | Used by the reusable workflow's optional `push` job. Add a push trigger filtered to development branches to check commit messages after manual merges; pass `range` to audit a specific commit range manually. |
| `scan-overrides` | Before publishing a release, pass `ref` (the promotion or release candidate SHA) and, if needed, `tag-pattern`. Fails if merged PR descriptions contain release-please overrides in the history since the nearest reachable matching tag, or in all reachable history if none matches. |
| `feature-changelog` | Manually draft a block for an existing feature branch by passing `head` and `base`; the regular PR check now offers this proposal automatically when a development-target PR is missing its block. |

For example, add this step to a release job in a split-branch repository:

```yaml
      - uses: fortify/shared-github/actions/fortify/pr-flow@<reviewed-sha>
        with:
          operation: scan-overrides
          ref: ${{ inputs.release_sha }}
```

Run the unit tests from the shared repository root:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s actions/fortify/pr-flow/tests
```
