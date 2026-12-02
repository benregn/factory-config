# Factory credentials and repository protection (v1, manual)

The factory publishes PRs as a **GitHub App**, never as a person. Two secret
mechanisms exist, fed from one token file:

| Mechanism | Used by | Where the secret lives |
| --- | --- | --- |
| `factory-git-credential` helper | `git fetch/push` over HTTPS in the job checkout, including inside the detached Zeroshot controller | `~/.local/state/factory/secrets/github-token` (0600) |
| `ZEROSHOT_GITHUB_TOKEN_FILE` | the `deliver` node's PR/MR API + git authority (App mode) — zeroshot's trusted token file, re-read per issuance, so a re-minted file refreshes a live run | `~/.local/state/factory/secrets/github-token` (0600) |
| `GH_TOKEN` env inside `factory run` | the issue fetch (`gh issue view`) | read from the same file at run time (per-command only — never exported into the zeroshot env, where it would shadow the file) |

Nothing writes the token into Nix, command arguments, git remotes, runtime JSON,
issue text, or job files other than the 0600 secrets file.

## 1. Create the App (once, GitHub UI)

Settings → Developer settings → GitHub Apps → New GitHub App:

- Any name, e.g. `benregn-factory`. Homepage URL can be the repo URL.
- **Uncheck "Webhook → Active".**
- Repository permissions — what Zeroshot's `--pr` delivery actually calls:
  - **Contents: Read & write** (clone/fetch, push the run branch)
  - **Pull requests: Read & write** (create + rediscover the PR, readiness)
  - **Issues: Read & write** (`gh issue view` for the frozen snapshot at submit; delivery also posts the idempotent "Zeroshot opened pull request" issue comment and the `Closes #N` reference goes in the PR body — Read-only makes the comment POST 403 and fails delivery after the PR already exists)
  - **Checks: Read** (`statusCheckRollup` during PR readiness)
  - **Commit statuses: Read** (combined-status rollups)
  - **Actions: Read** (failed-job log fetches: `actions/jobs/{id}/logs`)
  - **Administration: Read** (`rules/branches` rulesets — free private repos
    403 regardless and the shim answers no-rules; grant it anyway so real
    rules are honored where readable)
  - **Workflows: Read & write** (only needed if a run ever pushes a diff
    touching `.github/workflows/` — grant defensively)
  - Metadata: Read (mandatory, automatic)
  - Not needed: Members/collaborators, Environments, Secrets, Packages.
    The feedback authorization check queries
    `collaborators/<user>/permission`, which Metadata read already covers.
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

`--role` selects the permission set requested on the scoped token —
`worker` (default) carries everything git transport and Zeroshot delivery
need including `issues:write` (the post-PR comment POST 403s under read and
fails delivery *after* the PR exists); `control` is the narrower set the
coordinator's own `gh` calls use. Unlisted permissions stay `none` — the
App's own grant cannot widen an explicit request.

Runs may outlive the one-hour token: refresh the file in place — git
transport re-reads it per push via `!factory-git-credential`, and `factory
status` re-syncs the `github` connection from the file on each check.
Under the coordinator this is automatic (mid-run re-push every ~40 min);
by hand, mint into the same path — refresh, don't resubmit. The stop
deadline (`FACTORY_CONTROL_DEADLINE_MINUTES`, default 240) is a runaway
guard, no longer bounded by token validity.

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

## 5. exe.dev GitHub integration (GH_HOST mode)

> **Unsupported for submissions.** `GH_HOST` set to anything other than
> `github.com` now fails loudly at factory startup. The exe.dev proxy is
> repo-scoped and cannot answer the `GET /meta` version probe zeroshot >=16
> requires of non-github.com forges (Enterprise Server >= 3.22.2), so every
> submission fails deterministically at preflight before any run exists —
> and the receipt machine used to loop on it until the stop deadline.
> GitHub App mode (unset `GH_HOST`) is the only supported delivery. The
> rest of this section is kept for historical context only.

On exe.dev, `GH_HOST=github.int.exe.xyz` gives `gh` ambient credentials through
the internal GitHub host — no App token file is needed on the VM.
`bootstrap-vm.sh` detects this automatically: it queries
`https://reflection.int.exe.xyz/integrations`, and when a `type: "github"`
integration is attached it takes the hostname from that integration's
advertised clone URL and persists `GH_HOST=<host>` in
`~/.config/factory/config` unless you already configured a value. For bare
`gh` commands, export `GH_HOST` yourself; bootstrap leaves login startup
files untouched. `factory doctor` also hints at the integration when it
finds one and no token file exists.

The project's locked `software-factory` input is `git+ssh://git@github.com/…`,
but the VM has no github.com SSH key — only ambient credentials on the
internal host. So bootstrap additionally:

- adds GitHub's [published Ed25519 host key](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints)
  to `~/.ssh/known_hosts` without trusting keys from a network scan, and
- sets `url."https://<internal>".insteadOf` for `git@github.com:` and
  `ssh://git@github.com/` in the global gitconfig — Nix's git fetcher honors
  git config, so the locked input fetches via the internal https host with the
  ambient credential. This rewrite applies to all Git invocations by the
  dedicated worker account. If bootstrap reports a conflicting `insteadOf`
  rule, inspect the worker's Git configuration and remove or correct the
  stale rule before rerunning. Bootstrap does not replace existing rules or
  install a global credential helper.

(Per-checkout alternative if a rewrite is unwanted: `devenv.local.yaml` can
re-point `inputs.software-factory.url` at `git+https://github.int.exe.xyz/…`.)

The factory tools treat **`GH_HOST` as the credential-mode switch**:

- **Unset** → App mode: `secrets/github-token` file (sections 1–3), helper
  answers for `github.com`, canonical `https://github.com/...` remotes.
- **Set** → proxy mode: `gh`'s stored credential for `$GH_HOST` drives the
  repo-access check, the issue fetch, `factory-git-credential` (`gh auth token
  --hostname $GH_HOST`), and the `github.GH_TOKEN` delivery connection. Clones
  use `https://$GH_HOST/OWNER/REPO.git` (`gh repo clone` produces this
  automatically).

In proxy mode the credential is **ambient**: `gh` holds a (typically empty)
credential entry and `github.int.exe.xyz` injects real auth server-side —
there is no `mint-app-token.sh` step, no token file, and usually no
extractable token at all (`gh auth token` may print nothing while `gh api`
works fine). `factory-git-credential` exits silently on the internal host so
git proceeds unauthenticated and the proxy answers; the `github.GH_TOKEN`
delivery connection is synced at submit with whatever `gh auth token` yields,
or the placeholder `exe-ambient` — it exists only to satisfy the binding
while the proxy does the real auth. (Post-submit `zeroshot connection set`
does NOT reach a running controller — the binding is a submit-time snapshot,
which is why App mode uses the re-read token file instead.)

PR delivery additionally requires a **forge identity** Zeroshot discovers via
`gh auth token --hostname <remote host>`; `factory run` also passes
`--source-provider source.github` and, in proxy mode, `--source-base-url
https://$GH_HOST` to admit the non-github.com instance. The identity is
exposed as `GH_ENTERPRISE_TOKEN` (env) plus a placeholder persisted via
`gh auth login --with-token` when the entry has no token — both carry only
`exe-ambient`; real auth always comes from the proxy.

The same auto-detection covers the **model lane**: a `llm` integration makes
bootstrap set `FACTORY_PI_PROVIDER=gateway` and `FACTORY_GATEWAY_*` defaults
when no provider or gateway settings are already configured and it can
save or reuse a model in the worker config. The `FACTORY_GATEWAY_API_KEY`
value `exe-ambient` is a placeholder for the keyless gateway. To select a
model yourself, add a literal `FACTORY_PI_MODEL=vendor/model` assignment to
`~/.config/factory/config`, using an ID from the gateway's `/v1/models`
endpoint. If you've already set gateway fields, finish configuring that
provider manually.

The proxy is **repo-scoped**: only `/repos/OWNER/REPO/...` endpoints go
through (`/user`, `/rate_limit`-style global endpoints error with "only
/repos/OWNER/REPO/... is proxied" — `rate_limit` is tolerated but don't rely
on it). All factory probes therefore hit the allowlisted repo itself.

Because of that repo scoping, the factory profile replaces `gh` with a shim
(`bin/gh-repo-proxy-shim`, installed as `gh`) that handles the calls
Zeroshot's delivery makes beyond plain repo REST:

- `gh api meta` — Zeroshot treats any non-cloud host as GitHub Enterprise
  Server and requires `installed_version >= 3.22.2`. The shim returns that
  statically; the instance fronts github.com, which always satisfies it.
- `gh api graphql` — `--pr` delivery issues exactly one
  GraphQL call, the merge-queue probe before push. The shim retries through
  the proxy, falls back to `api.github.com` with the App token in
  `$FACTORY_STATE_DIR/secrets/github-token` when present (which covers every
  query, not just this one), and otherwise answers `mergeQueue: null` —
  truthful for repositories without a merge queue. Any other query without
  an App token fails loudly naming the proxy limitation.

Independently of `GH_HOST`, `gh api repos/.../rules/branches/...` falls back
to `[[]]` — one empty page in `--paginate --slurp` shape — when GitHub
answers its plan-gating 403 ("Upgrade to GitHub Pro or make this repository
public"). Private repositories where branch rulesets are gated cannot have
them, so no rules is truthful — Zeroshot's pull-request-readiness check
otherwise treats the 403 as fatal, and a bare `[]` as "no pages". Other
failures propagate with the original output and exit status.

Everything else — every `repos/...` endpoint, `gh auth`, `gh repo` — execs
through to the real `gh` unchanged, as do all calls when `GH_HOST` is unset
or a cloud host (`github.com`, `*.ghe.com`).

The authoring identity is exe.dev's GitHub App, not your own App — confirmed
working: PRs it opens are App-authored, which satisfies the "never a person"
requirement; keep it off every ruleset bypass list exactly as with your own
App, and verify the author on the first delivered PR.

Setup on the VM (when bootstrap already persisted GH_HOST, only the clone is
needed; otherwise export it yourself first):

```sh
export GH_HOST=github.int.exe.xyz          # or add to ~/.config/factory/config
gh auth status --hostname $GH_HOST         # must show a logged-in credential
gh repo clone benregn/sound-shelf ~/factory-work/sound-shelf-issue-N-a1
cd ~/factory-work/sound-shelf-issue-N-a1
git switch -c factory/issue-N-a1 origin/main
devenv --profile factory shell factory doctor   # reports "credential mode: GH_HOST=..."
```

Issue URLs passed to `factory run` stay canonical `https://github.com/...`.

Two things to verify on the first proxy-mode run (the spec's VM attribution
check): **who authors the PR** — the exe.dev credential may not be your App;
`factory doctor` prints the identity it can see — and that the protected-main
ruleset still applies to PRs it opens. If delivery fails or attribution is
wrong, fall back to the App path above (sections 1–3) — never to a personal
token.

## 6. Switching a checkout between modes

From proxy mode to App mode (e.g. a VM that can reach github.com, or a
local machine):

1. Remove `GH_HOST=...` from `~/.config/factory/config` — the file wins over
   an unset shell env.
2. Store a fresh installation token at
   `~/.local/state/factory/secrets/github-token` (0600, §2).
3. Point `origin` at github.com over **https** — the credential helper is
   per-host and an ssh remote bypasses it:
   `git remote set-url origin https://github.com/OWNER/REPO.git`
4. Connectivity probe — App mode requires direct api.github.com/github.com
   access; the proxy can't be used in this mode:
   `GH_TOKEN="$(cat ~/.local/state/factory/secrets/github-token)" gh api repos/OWNER/REPO`
5. `devenv --profile factory shell factory doctor` — should report the App
   token path and a repo-access pass.

What still applies in App mode: `meta` isn't called at all for github.com
(cloud hosts skip the GHES version check) and `graphql` goes straight to
api.github.com — the shim only remains for the plan-gated `rules/branches`
answer on free private repositories.
