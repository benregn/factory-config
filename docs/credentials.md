# Factory credentials and repository protection (v1, manual)

The factory publishes PRs as a **GitHub App**, never as a person. Two secret
mechanisms exist, fed from one token file:

| Mechanism | Used by | Where the secret lives |
| --- | --- | --- |
| `factory-git-credential` helper | `git fetch/push` over HTTPS in the job checkout, including inside the detached Zeroshot controller | `~/.local/state/factory/secrets/github-token` (0600) |
| `zeroshot connection github` | the `deliver` node's `github.GH_TOKEN` binding (PR/MR API) | Zeroshot's local connection store |
| `GH_TOKEN` env inside `factory run` | the issue fetch (`gh issue view`) | read from the same file at run time |

Nothing writes the token into Nix, command arguments, git remotes, runtime JSON,
issue text, or job files other than the 0600 secrets file.

## 1. Create the App (once, GitHub UI)

Settings → Developer settings → GitHub Apps → New GitHub App:

- Any name, e.g. `benregn-factory`. Homepage URL can be the repo URL.
- **Uncheck "Webhook → Active".**
- Repository permissions:
  - **Contents: Read & write** (branch push)
  - **Pull requests: Read & write** (open the PR)
  - **Issues: Read** (`gh issue view` for the frozen snapshot)
  - Metadata: Read (mandatory)
- "Only on this account", create, then **Install App** on the one allowlisted
  repository only.

Record the **App ID** (app settings page), the **Installation ID** (the number
in `…/settings/installations/<id>` after installing), and generate a **private
key** (PEM download — keep it on the trusted machine, never on the worker).

## 2. Mint an installation token (per job, ~1h validity)

```sh
cd factory-config
contrib/mint-app-token.sh \
  --app-id 123456 --installation-id 45678901 \
  --key ~/secrets/benregn-factory.private-key.pem \
  --repos benregn/sound-shelf \
  > ~/.local/state/factory/secrets/github-token
chmod 600 ~/.local/state/factory/secrets/github-token
```

Plan the job inside token validity: record a stop deadline of **at most 45
minutes** for a fresh one-hour token (`FACTORY_DEADLINE_MINUTES`). The operator
watches the deadline; on expiry, refresh the file and deliberately resume or
start a new attempt — a detached controller does not pick up a changed shell
token, and v1 has no refresh broker.

## 3. Verify identity

Installation tokens cannot call `/user` (that endpoint is for user tokens).
Prove the token the way the job uses it — read access on the allowlisted
repository and, for identity, the installation's repository list:

```sh
GH_TOKEN="$(cat ~/.local/state/factory/secrets/github-token)" \
  gh api repos/benregn/sound-shelf --jq .full_name
GH_TOKEN="$(cat ~/.local/state/factory/secrets/github-token)" \
  gh api installation/repositories --jq '.repositories[].full_name'
# -> benregn/sound-shelf   (only repos the App is installed on)
```

`factory doctor` performs the repo-access check and warns on failure.

## 4. Protect main (once, repo settings)

Branches → Add ruleset (or classic protection) for `main`:

- Require a pull request: **≥1 approval**, **require review from Code Owners**
  (a `.github/CODEOWNERS` file naming you, e.g. `* @benregn`, must exist).
- **Dismiss stale approvals** when new commits land (or require approval of the
  latest push) so the App cannot replace approved code unnoticed.
- Require status checks: the project's CI jobs (e.g. `Extension`, `Backend
  build and quality`).
- Block force pushes and deletions; **do not** put the App on any bypass list;
  enforce the rules for administrators too.
- Keep production secrets and privileged workflows away from PRs authored by
  the App (no `pull_request_target` on its work).

Prove it before treating an open PR as a factory delivery: try pushing to
`main` directly (must fail), approve-less merge (must fail), and confirm the
App's PR sits "waiting for review" until you approve.

## 5. exe.dev GitHub integration (alternative, unproven)

exe.dev's `github.int.exe.xyz` proxy can clone/push without a VM-local token,
but its compatibility with Zeroshot's native forge delivery is **not
established**. Smoke-test it on the VM first; if PR delivery fails, use the
custom App above against ordinary `github.com` URLs — never fall back to a
personal token.
