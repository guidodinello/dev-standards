# dev-standards

Repo governance and engineering standards, applied consistently across every repo I
own — as opposed to hand-configuring each one and letting them drift.

The templates are a [Copier](https://copier.readthedocs.io/) template: `copier.yml`
plus `templates/copier/`, laid out as the files land in a repo (`.jinja` files are
rendered, the rest copied verbatim). This repo self-hosts its own baseline
(`.pre-commit-config.yaml`, `.github/workflows/ci.yml`, `.github/dependabot.yml`, ...)
rendered from that template via `./init.py dev-standards --render-to`, the same as any
other repo onboarded with this tool. A repo bootstrapped now records the template
commit and its answers in `.copier-answers.yml`, and `./sync.py --apply` later opens a
PR on it whenever the template changes (§ Syncing template changes). Repos
bootstrapped before that (e.g. `herdr-routines`) have no answers file yet, so sync
skips them until `./sync.py adopt` onboards them: see [docs/template-sync.md](docs/template-sync.md).

Because Dependabot only scans checked-in files, its version bumps (a
`pre-commit-hooks` rev, a `checkout` SHA pin) never reach the `templates/copier/`
file they were rendered from, which `tests/test_self_host.py` then catches as
drift. `.github/workflows/sync-self-host-templates.yml` runs `sync_self_host.py`
on Dependabot's own PRs to propagate the bump automatically (reusing the same
GitHub App as `dependabot-automerge.yml`, for the same GITHUB_TOKEN-permissions reason —
see docs/github-standard.md § Dependabot); without that App configured, run
`./sync_self_host.py` by hand when that test goes red. The same applies to
`.github/workflows/release.yml`, a checked-in copy of the release template kept only
so Dependabot sees its SHA pins. This repo doesn't cut releases: don't push `v*` tags
here, since that workflow would run.

## Bootstrapping a new repo

```bash
./init.py my-repo --apply                  # ~/projects/my-repo, autodetected
./init.py my-repo --path ~/other/dir --apply
```

Run it from this checkout: the shebang is `uv run`, which runs it in this project's
environment, where Copier is a dependency (`uv run ./init.py` works the same).

One command instead of the manual sequence below: detects Python version,
dev-dependency style, and test presence from the target repo's own
`pyproject.toml`/layout; renders the Copier template with those values as its
answers (plus `.copier-answers.yml`); adds a `{"profile": "baseline"}` entry to `github-standard.json`; then
delegates to `github-standard.py --apply`. Dry run by default; every detected
value has an override flag (`--python`, `--dev-style`, `--tests`/`--no-tests`,
`--locked`, `--branch`); `--release` additionally renders the release workflow (see § Releases). Refuses to overwrite a file that already exists
(`--force` to override, except `CHANGELOG.md`, which is the repo's own once it exists)
and never touches an already-registered repo's JSON entry. It writes
`.copier-answers.yml` only when every other rendered file was written too: a file kept
because it already existed wasn't rendered from that template commit, so the answers
file would be wrong (`--force` renders them all; an existing `CHANGELOG.md` doesn't
count: `copier update` never renders it, so a sync neither adds nor changes it). With `--apply` it refuses a dirty
dev-standards checkout or a HEAD that isn't on `origin/main` (the answers file would
record a template commit the remote doesn't have); a dry run only warns. It also warns
when the checkout is behind the remote, or when it can't tell because `git ls-remote`
failed (it can't prompt either: see "git can't prompt" under § Syncing template changes).
`--render-to` renders whatever is checked out.
It warns, without changing anything, when the project's ruff config sets a `select`
without `ALL`:
that replaces ruff's default checks, and `extend-select` adds to them.
A `gh` or `git` call that gets stuck is ended after 60 s: before the first write it stops
the run with nothing written, and `--checks` stops the same way instead of guessing. In
the follow-up checklist, which runs after the writes, it is reported, the rest of the
checklist still prints, and the exit code is 1.

Required status checks are deliberately **not** part of this — a check
context has to be read off a real CI run and hand-confirmed (see
`docs/github-standard.md` § Required checks). Run `./init.py my-repo --checks`
once CI has gone green at least once; it prints the single `CI` context pinned
with `integration_id` 15368 (or the per-job contexts plus a hint, if the repo's CI
lacks the aggregate job or the branch tip has no finished `CI` run yet) to paste rather than writing it, since the JSON entry is by then a nested structure this
script won't touch automatically. You paste it into your local, gitignored
`github-standard.json` — there is no PR for that step, and `--checks` needs the repo's
entry to exist already (it refuses an unregistered repo).

To adopt only one piece, render to a scratch dir and copy the file you want
(`./init.py my-repo --render-to /tmp/out --apply`), or `cp` a verbatim file straight
from `templates/copier/`. For a non-Python repo `init.py` doesn't cover, see
`shell-utils` for that shape.

## Syncing template changes

```bash
./sync.py                     # dry run: every repo in this checkout's github-standard.json
./sync.py my-repo             # dry run: one registered repo
./sync.py my-repo --apply     # open (or update) that repo's sync PR
./sync.py --apply             # ... for every registered repo
./sync.py --config path/to/github-standard.json
./sync.py adopt my-repo       # dry run: onboard a repo with no .copier-answers.yml
./sync.py adopt my-repo --apply
```

Previews what the current template (dev-standards' `main` HEAD) would change in each
registered repo. For every repo with a `.copier-answers.yml` on its default branch it
makes a fresh shallow clone in a temp dir (`gh repo clone`, so private repos work), runs
`copier update`, and prints the diff. Each repo is reported as `skipped` (opted out in
the config, below; never cloned), `not onboarded` (no answers file), `unchanged`, `clean` (flagged "answers only" when only `_commit`
moved), `conflicts` (Copier's inline markers are left in the diff) or `error`.

When the repo's Dependabot and the template both bumped the same pin, the conflict is
resolved to the newer version, but only when the two sides differ in nothing but pins (a
pre-commit `rev`, or a SHA-pinned `uses:` with its `# vX` comment). When the template
changed nothing but pins in a conflicted file since the repo's last sync, the file is the
repo's own with those pins bumped, however Copier's merge aligned it. The template's
rename of the `ruff` hook to `ruff-check` counts with the pins, for the hook in the repo's
`astral-sh/ruff-pre-commit` entry only. Anything else stays a conflict. Each repo also
lists the template files it doesn't have (except
`_skip_if_exists` ones like `CHANGELOG.md`): Copier reads a missing file as deleted on
purpose and never adds it back, so a file lost at adoption stays lost unless reported. Without `--apply` it is a dry run: it reads `github-standard.json`, clones,
and deletes the clones; it never creates a branch, pushes or opens a PR.

`--apply` opens one PR per repo with a real change, titled `chore(dev-standards): sync
templates to <template commit>`, from the branch `dev-standards/sync` into the repo's
default branch:

- The commit is made through GitHub's API (`createCommitOnBranch`), so GitHub signs
  it and rulesets that require signed commits accept it. The PR body links the
  template range, lists the changed files and any pins resolved, and links issue #53.
- `unchanged` and "answers only" repos get no PR.
- A sync whose every change is a pin bump (a pre-commit `rev`, a SHA-pinned `uses:`;
  plus `_commit`) gets auto-merge (squash), so it lands once the required checks
  pass. Anything else waits for a human, and a rerun that is no longer pin-only turns
  auto-merge back off. A repo that refuses to turn auto-merge on still gets its PR; the
  refusal is printed. Turning it off comes before the branch moves, and if that fails
  the repo fails and its branch and PR stay as they were: otherwise a change nobody
  reviewed could merge itself.
- `conflicts` get a draft PR listing the conflicted files. If GitHub refuses the
  draft (draft availability on private repos has depended on the plan), a normal PR
  titled `[conflicts] ...` that says not to merge. Either way CI stays red while a
  marker remains: the rendered pre-commit config runs `check-merge-conflict` on every
  file.
- Re-running is safe. If `dev-standards/sync` exists, its head must be a commit
  `sync.py` made (GitHub-made and verified, on the base commit, with exactly the
  content its `Dev-Standards-*` trailers describe), with or without an open PR.
  Anything else (a conflict fix, an amended sync commit, GitHub's "Update branch") is
  never overwritten: merge or close that work and delete the branch to sync again.
  When the branch already holds the current result, no commit is made, and the PR is
  still opened or its title and body corrected, so a run that failed halfway is
  repaired by the next one. When the template or the default branch moved, the branch
  is rebuilt as one fresh commit on the default branch and the same PR updated. A
  sync PR closed without merging isn't reopened for the same template commit (matched
  by its head commit, not its title).
- A file the API commit can't carry (a new executable or symlink, a mode change) is
  reported by the dry run, and `--apply` refuses that repo.
- It needs gh's token to have the `workflow` scope (a sync usually edits
  `.github/workflows/`) and stops before writing anything if it doesn't, or if the
  scopes can't be read (`gh auth refresh -s workflow`).

Exits 1 if any repo errored or its PR step failed; the other repos still run. A `gh` or
`git` call that gets stuck is ended after a limit (60 s, 300 s for a clone) and is that
repo's failure. A write that times out may or may not have reached GitHub: it is reported
as unknown, that repo's later steps don't run, and the next run reads the state again and
finishes what is missing.

- **Copier's own git calls have no limit.** `copier update` fetches the template from its
  remote, so a stuck connection there can still hang the run. Ctrl-C stops it.
- **git can't prompt.** Every git call these scripts make to a remote (clones, the files a
  blobless clone downloads later, `init.py`'s `git ls-remote`) runs without a terminal, so
  a passphrase or an unknown host key is a failure. git's or ssh's own message is on the
  repo's `[error]` line, or in `init.py`'s warning. Use an agent (ssh-agent, 1Password, a
  keychain), and connect to the host once by hand.
- **`_src_path` must be a URL or path git can clone.** `init.py` and `adopt` write the
  full URL. A hand-written Copier shorthand (`gh:owner/repo`) is that repo's `error`.

To keep a repo out of template sync, give its `github-standard.json` entry a reason:
`"template_sync": {"skip": "diverged on purpose, see ..."}`. `sync.py` reports it as
`skipped` and `adopt` refuses it. A `template_sync` entry that isn't exactly a non-empty
`skip` reason (an empty one, a misspelled key, an extra key) is that repo's `error`,
never a sync.

### Onboarding a repo bootstrapped before Copier

`./sync.py adopt my-repo` writes the `.copier-answers.yml` such a repo lacks:

- **Answers** come from `init.py`'s own detection (`detect_answers`), plus `branch`
  (the default branch), `release` (has `.github/workflows/release.yml`) and `locked`
  (CI runs `uv sync --locked`).
- **`_commit`** is the dev-standards commit whose render differs least from the repo's
  files, among the `main` commits that changed the template and render the same files
  as the current one. Ties go to the newest.
- **The dry run** prints the answers, each candidate's score, the residual (the lines
  that still differ from the chosen render) and the diff the first sync would make.
  `copier update` treats the residual as the repo's own edits and keeps it in every
  later sync (a rendered file the repo lacks stays missing), so a residual line that
  should follow the template is fixed by hand.
- **A wrong answer** is fixed in `.copier-answers.yml` on the PR branch before merging.
  Closing the PR instead makes a re-run at the same template commit skip it as
  declined.
- **`--apply`** opens a PR, on the same `dev-standards/sync` branch and with the same
  safety rules as a sync PR, that adds only `.copier-answers.yml`. Once it merges,
  `./sync.py my-repo --apply` opens the first sync PR.

## GitHub repo config

```bash
cp github-standard.example.json github-standard.json   # fill in your real repos
./github-standard.py                                    # audit, dry run by default
./github-standard.py --apply                             # write
```

A declarative baseline (repo settings, security features, Actions fork PR approval,
branch rulesets) plus an idempotent audit/apply script. Full rationale: [docs/github-standard.md](docs/github-standard.md).

`github-standard.json` is gitignored — it necessarily names your real repos and org.
`github-standard.example.json` documents the schema with placeholder data.

## CI / pre-commit templates

`templates/copier/.pre-commit-config.yaml.jinja` and
`templates/copier/.github/workflows/ci.yml.jinja`, rendered by `init.py` (see above).

Baseline for a Python repo with no CI yet (or a thin one) — lint (ruff) + test
(pytest), mirrored between local pre-commit and a required CI gate. An aggregate
`CI` job `needs:` every other job, so the ruleset requires that one context
(pinned `integration_id` 15368) instead of a list that rots when jobs are renamed. Deliberately
narrow: no typecheck, no path filtering — see the comments at the top of each
template for when to add them. Rendered per repo, not symlinked: the Python version,
install command, branch and test job vary per repo (the Copier answers), unlike the
guideline files a sibling tool (`push-guidelines.sh`, in `claude-dotfiles`) keeps
byte-identical across repos.

## Releases

```bash
./init.py my-repo --release --apply      # adds .github/workflows/release.yml
cp templates/copier/.github/workflows/release.yml <repo>/.github/workflows/   # JS repos
```

Opt-in, for libraries and distributed apps only. A pushed `vX.Y.Z` tag becomes a GitHub
Release: the workflow checks the tag against the manifest version, takes the notes from
that version's `CHANGELOG.md` section, builds and attaches the artifacts (Python: wheel +
sdist via `uv build`; JS/extension: a `BUILD_COMMAND`/`ARTIFACTS` hook), with
`contents: write` on that one job only. The policy (SemVer, curated changelog,
`chore(release)` PR then annotated tag) is in `docs/github-standard.md` § Releases.

## CI runners

The CI and Dependabot auto-merge workflows (`templates/copier/.github/workflows/`) both read the
`CI_RUNNERS` repo variable to pick where their jobs run:

```yaml
runs-on: ${{ fromJSON(vars.CI_RUNNERS || '["ubuntu-latest"]') }}
```

Unset means GitHub-hosted `ubuntu-latest` — the default, no action needed. This exists
because a **private** repo's free GitHub-hosted minutes run out, and every job then
refuses to start with "recent account payments have failed or your spending limit
needs to be increased" (hit on `truco`). A public repo has unlimited free minutes and
needs none of this.

`dependabot-automerge.yml` follows the same variable rather than staying pinned to
`ubuntu-latest`: the billing block hits it exactly like any other job on a private
repo, and it only runs `dependabot/fetch-metadata` and `gh`, both of which work on
the homelab runner (`gh` and the actions' bundled node ship with the runner install).
An offline self-hosted runner just delays this job rather than blocking a merge —
`auto-merge` isn't in any repo's `required_status_checks`, and the job's own
`if: github.event.pull_request.user.login == 'dependabot[bot]'` already keeps human and fork PRs off it.

Point CI at the homelab HP:

```bash
gh variable set CI_RUNNERS -R guidodinello/<repo> --body '["self-hosted","linux","x64"]'
```

Go back to GitHub-hosted:

```bash
gh variable delete CI_RUNNERS -R guidodinello/<repo>
```

Declaratively, `github-standard.py` can manage the same variable via a repo's
optional `"ci_runners": [...]` key — see `docs/github-standard.md` § CI runners.
It only ever writes a variable a repo explicitly declares; it never unsets one.

### Registering a runner on the homelab HP

**Self-hosted runners on a personal GitHub account are registered per repository —
there's no org-level pool to share.** Do this once per repo that needs it:

```bash
# from this machine — mints a short-lived registration token
gh api -X POST repos/guidodinello/<repo>/actions/runners/registration-token -q .token
```

```bash
# on the HP (ssh hp) — matches the naming of the runners already registered
# on fitted (homelab-hp, homelab-hp-2) and weekly-highlights (homelab-hp-weekly-highlights)
mkdir -p ~/actions-runner-<repo> && cd ~/actions-runner-<repo>
curl -o runner.tar.gz -L https://github.com/actions/runner/releases/download/v2.337.0/actions-runner-linux-x64-2.337.0.tar.gz
tar xzf runner.tar.gz
./config.sh --url https://github.com/guidodinello/<repo> --token <TOKEN> \
            --name homelab-hp-<repo> --labels homelab,hp --work _work --unattended
sudo ./svc.sh install "$USER" && sudo ./svc.sh start
```

`self-hosted`, `Linux`, and `X64` are added automatically as read-only labels; the
`--labels` flag above only adds the extra custom ones. Labels match
case-insensitively, which is why `CI_RUNNERS`'s lowercase `"linux"`/`"x64"` still hit a
runner registered with `Linux`/`X64`.

Caveats, in order of how likely they are to actually bite:

- **Private repos only.** A self-hosted runner on a public repo lets a fork's PR run
  arbitrary code on the box. Every repo this applies to is private.
- **An offline runner queues CI forever, with no timeout.** If the HP (or its network
  path) is down while `CI_RUNNERS` is set, every PR blocks indefinitely rather than
  falling back — `gh variable delete` is the escape hatch, not a workflow retry.
- **Start the runner from a clean shell, not one with a venv activated.** The runner
  inherits the environment of whatever process started it. A leaked `VIRTUAL_ENV`
  silently redirects `uv pip install` into the wrong environment inside every job that
  takes the optional-dependencies branch of this template's install step — install and
  start the service (`svc.sh`) from a plain login shell, never from inside an
  activated `.venv`.
- **The uv cache lives on the host, under the account that runs the service**
  (`setup-uv` sets `UV_CACHE_DIR` to `~/.cache/uv` there and prunes it) — it's shared
  and pruned across every repo's runner on that account, not sandboxed per repo.

## Dependabot

```bash
cp templates/copier/.github/dependabot.yml                      <repo>/.github/
cp templates/copier/.github/workflows/dependabot-automerge.yml  <repo>/.github/workflows/
```

Version-update PRs (uv + pre-commit hook revs + GitHub Actions pins, weekly),
auto-merged when patch/minor and left for manual review on major and for every
GitHub Actions bump (SHA pins, see `docs/github-standard.md` § Supply chain). Each version waits
7 days after release before Dependabot proposes it (`cooldown`), and majors arrive as
their own PRs instead of inside the group; security updates are never delayed.
Distinct from the
vulnerability-alert/automated-security-fix settings `github-standard.py` already
turns on via the API — those are security-only; this is routine currency. Needs
`allow_auto_merge: true` at the repo level, already in the baseline settings.
`dependabot-automerge.yml` is fully generic; `dependabot.yml` needs its `directory`
adjusted for anything but a single-package repo with `pyproject.toml` at the root.
