# `fortify-pr-bot` GitHub App

The [PR flow](README.md) merge job uses the
[`fortify-pr-bot`](https://github.com/apps/fortify-pr-bot) App, owned by the
`fortify` org. This page records its setup, for audits or for creating it
again. To enable the existing App for a repository, see
[Enable a repository](README.md#enable-a-repository).

## Why an App

GitHub doesn't run `push` workflows for merges made with `GITHUB_TOKEN`. An
App installation token does, so CI and release-please run after a `/merge`.

Keep this App separate from release Apps such as `fcli-release-bot`. Anyone
with the private key can create tokens for every repository where the App is
installed, so its permissions and installation should stay minimal.

## Registration settings

Create it from [**New GitHub App**](https://github.com/organizations/fortify/settings/apps/new)
under the `fortify` org:

| Setting | Value |
|---|---|
| Name | `fortify-pr-bot` |
| Homepage URL | `https://github.com/fortify/shared-github` |
| Callback URL, device flow, request user authorization | Off/empty |
| Webhook | **Active** cleared; no events |
| Where can this GitHub App be installed? | **Only on this account** |

Repository permissions (everything else **No access**):

| Permission | Access | Used for |
|---|---|---|
| Actions | Read | Listing workflow runs on the PR head |
| Contents | Read and write | Merging; reading history |
| Issues | Read and write | Reading and posting PR comments |
| Pull requests | Read and write | Reading reviews, merging |
| Metadata | Read (mandatory) | Repository access |

No organization or account permissions. Don't grant **Workflows** or
**Actions** write: the
[live pilot](https://github.com/fortify/pr-flow-test/pull/3) merged a PR that
changed a workflow file, and the merge triggered that workflow, without
either. The merge goes through the PR merge API. Direct `git push` of
workflow changes would need **Workflows** write, but this App doesn't push.

The reusable workflow requests exactly these permissions when creating the
token, so a token can't exceed them even if the App later gains more.

## After registration

1. Copy the **Client ID** from the App's settings page.
2. Under **Private keys**, generate a key and download the `.pem` file.
3. Under **Install App**, install it on `fortify` with **Only select
   repositories**, choosing the repositories that use PR flow.
4. Create org Actions variable `PR_FLOW_APP_CLIENT_ID` with the client ID, and
   org Actions secret `PR_FLOW_APP_PRIVATE_KEY` with the full `.pem` contents.
   Set both to **Selected repositories**, using the same repositories as the
   installation.
5. Delete the local `.pem` file.

To rotate the key, generate a new one, update the secret, verify a `/merge`,
then delete the old key in the App settings.

## Branch rule bypass

Don't add this App to ruleset bypass lists. It merges through PRs and should
be subject to the same rules as other merges. If a ruleset blocks a merge,
change the PR or the ruleset instead.
