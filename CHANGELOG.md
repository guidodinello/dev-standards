# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- Initial project bootstrap with dev-standards baseline
- `github-standard.py` manages the Actions "Approval for running fork pull request workflows from contributors" setting on public repos (`defaults.actions.fork_pr_contributor_approval`, default `all_external_contributors`, per-repo `actions_overrides`); private repos are skipped
- Dependabot templates (`templates/dependabot/{python,npm}.yml`, and this repo's own `.github/dependabot.yml`) wait 7 days after a release before proposing it (`cooldown: default-days: 7`; security updates are not delayed), and keep majors out of the dependency group (`update-types: [minor, patch]`) so a breaking major gets its own PR instead of blocking the safe ones
- Dependabot auto-merge (`templates/dependabot/automerge.yml`) gates on the PR author instead of `github.actor`, mints its App token with only `contents: write` and `pull-requests: write`, and no longer auto-merges `github-actions` bumps (reported in the job summary); the same author gate and a `contents: write`-only token apply to `sync-self-host-templates.yml`
- Every workflow (CI template, automerge, sync, and their checked-in copies) SHA-pins its actions and sets `persist-credentials: false` on checkout; tests enforce it for all rendered and checked-in workflows
- CI template gains an `Audit workflows` job running a pinned zizmor; it started advisory and is now in the aggregate `CI` check's `needs:`, so a finding blocks the merge
- Copier template spike (#53): `copier.yml` + `templates/copier/` render the CI workflow and pre-commit config byte-equal to `init.py`, as the first step towards syncing template changes into existing repos with `copier update`; findings and roadmap in `docs/template-sync.md`
- `sync.py` (#53): a dry run of `copier update` over every repo in `github-standard.json` that has a `.copier-answers.yml`, in fresh shallow clones, reporting each as not onboarded / unchanged / clean / conflicts / error with the diff. Pin-only conflicts (both sides bumped the same pre-commit `rev` or SHA-pinned action) resolve to the newer version; anything else stays a conflict. Never branches, pushes or opens PRs
- `sync.py --apply` (#53): opens or updates one sync PR per repo with a real change, from `dev-standards/sync` into the default branch, with a GitHub-signed commit (`createCommitOnBranch`). Answers-only and unchanged repos are skipped; conflicts get a draft (or a `[conflicts]` PR if GitHub refuses the draft). Re-runs never duplicate a PR, never overwrite a branch head `sync.py` didn't make (checked by committer, signature, parent and content, not trailers alone), repair a PR left stale by a failed run, and don't reopen a declined sync. Needs the token's `workflow` scope and stops if it can't verify it. Files the API commit can't carry (executables, symlinks, mode changes) are reported by the dry run and refused by `--apply`. The pre-commit template gains `check-merge-conflict --assume-in-merge`, so conflict markers fail CI in any file

- `sync.py adopt <repo>` (#53): onboards a repo bootstrapped before Copier. Its answers come from `init.py`'s detection (now `detect_answers`, shared), `_commit` is the template commit whose render differs least from the repo's files, and the dry run shows the residual that later syncs keep as the repo's own plus the first sync's diff. `--apply` opens a signed PR adding only `.copier-answers.yml`, through the same branch and safety checks as a sync PR
- Per-repo opt-out from template sync in `github-standard.json`: `"template_sync": {"skip": "<reason>"}`. `sync.py` reports the repo as `skipped` without cloning it, `adopt` refuses it, and a malformed entry is that repo's error

### Changed
- `init.py` renders every template through Copier (#53). Its detection becomes the Copier answers, and each bootstrapped repo gets a `.copier-answers.yml` for later `copier update` syncs. All templates now live in `templates/copier/` (the plain `templates/ci`, `templates/pre-commit`, `templates/github`, `templates/release` and the Python Dependabot templates are gone; `templates/dependabot/npm.yml` stays). The release workflow is a `release` answer and `CHANGELOG.md` is never overwritten, even with `--force`. Copier is a project dependency, so `init.py` runs through `uv run` (its shebang) from this checkout. Bootstrapping a real repo now refuses a dirty dev-standards checkout or a HEAD that isn't on `origin/main`, and warns when the checkout is behind the remote.
- Dependabot auto-merge, release and sync-self-host workflows pass zizmor's `auditor` persona: per-PR `concurrency` that never cancels a run (keyed on the PR number), a comment on each non-default permission, named jobs, and an inline `secrets-outside-env` ignore on the two Dependabot-only jobs, whose runs get only Dependabot secrets, so an environment can't hold the App secrets
- CI template's `Audit workflows` job (and this repo's own CI) runs zizmor with `--persona auditor`, so auditor-level findings fail the merge instead of only the default persona's. An intentional exception is an inline `# zizmor: ignore[<rule>] <reason>` comment (see docs/github-standard.md § Supply chain); a repo's own workflows are audited at this level once its sync PR lands
- dev-standards itself requires Python 3.14 (`requires-python`, ruff `target-version`, this repo's pre-commit and CI): `init.py` and `sync.py` run on 3.14 via `uv run`, and the PEP 563 `__future__` annotations import is gone from the scripts. The templates and the Copier default are unchanged, so adopting repos render the same files as before. `github-standard.py` runs under the system `python3` (outside the venv) and now needs Python 3.10 or newer: on 3.9 it fails at import, where it used to run until its drift check
- Dependabot auto-merge and sync-self-host workflows pass the App ID to `create-github-app-token` as `client-id` instead of the deprecated `app-id` (#77). The action reads both inputs into the same value, so the `AUTOMERGE_APP_ID` secret is unchanged
- CI template's `Audit workflows` job (and this repo's own CI) runs zizmor 1.33.1 instead of 1.31.1. It finds nothing new in the template's workflows; a repo's own workflows are audited by the new version once its sync PR lands

### Fixed
- Template sync no longer adds the template's placeholder `CHANGELOG.md` to a repo that has none (#53). `_skip_if_exists` skips a file only when it exists, so `copier update` rendered it into every repo without a changelog; `copier.yml` now also excludes it on update, so it is rendered on the first copy only (`init.py`) and a sync never adds or changes it. The template changelog gets blank lines around its headings and lists (markdownlint MD022/MD032)
- CI template's `setup-uv` steps no longer upload the uv cache on persistent homelab runners (`enable-cache: ${{ !contains(runner.name, 'homelab') }}`, ported from fitted Issue 361): the HP box keeps `~/.cache/uv` on disk and shares it across runners, so the upload compressed and pushed ~900 MB per run (11 of 11 minutes of `Lint Python` on system-one's first run). Ephemeral runners, including self-hosted services like Ubicloud, still cache.
- CI template's pre-commit `actions/cache` step is skipped on persistent homelab runners (`if: ${{ !contains(runner.name, 'homelab') }}`): `~/.cache/pre-commit` is already on the HP box's disk, and restoring or saving it there cost ~90 s per config change and CPU on a shared box.
- `init.py --checks` no longer says a repo lacks the aggregate `CI` job when the job exists but the branch tip has no `CI` check-run yet (its run still going, or cancelled before the aggregate job ran); it says so and suggests re-running once CI finishes or using `--branch`
- Dependabot auto-merge no longer reports "not configured" on a run Dependabot didn't trigger: a follow-up commit pushed to the PR by an App (dev-standards' template sync) starts a run with Actions secrets, not Dependabot secrets, so `AUTOMERGE_APP_ID` read empty there although the App is set up
- `sync.py` and `sync.py adopt` work on macOS: they resolve their temp dir before handing it to Copier. macOS puts it under `/var`, a symlink to `/private/var`, and Copier failed every sync with `ValueError: ... is not in the subpath of ...`
- `sync.py` reads the `github-standard.json` next to the script by default, like `init.py` and `github-standard.py`, instead of a hardcoded `~/projects/dev-standards/github-standard.json`

## [0.1.0] - YYYY-MM-DD

### Added
- Project scaffolded
