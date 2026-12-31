#!/usr/bin/env python3
"""github-standard — audit/apply the GitHub repo-config baseline.

Why: `push-guidelines.sh` solved config drift for *file* content pushed into
project repos. This solves the same problem for *GitHub repo settings and
branch rulesets* — before this, the baseline (delete_branch_on_merge, a
squash-only pull_request ruleset, required_signatures, etc.) existed only as
four hand-configured repos that had quietly drifted from each other. See
docs/github-standard.md for the full rationale and the two pinned exceptions
(fitted, pullscope).

This is Python, not bash+jq, because the payload GitHub actually wants *is*
JSON (ruleset bodies), and diffing/merging nested JSON structures correctly
(order-insensitive, partial per-rule overrides) is native here and fragile in
jq. `push-guidelines.sh` stays bash because rsync is the right tool for
syncing files; this is the right tool for syncing structured API state.
Output style (colored [INFO]/[WARN], dry-run default, --apply to write,
optional single-repo argument, "keep going on per-target failure") matches
push-guidelines.sh deliberately — same house pattern, different substrate.

Usage:
    ./github-standard.py                  # audit every repo in the config
    ./github-standard.py --apply          # actually write
    ./github-standard.py knowledger-bot   # one repo, dry run
    ./github-standard.py knowledger-bot --apply

Requires: `gh` CLI, authenticated with a token that has the `repo` scope.
"""

import argparse
import copy
import json
import subprocess
import sys
from pathlib import Path

import timed_run

CONFIG_PATH = Path(__file__).resolve().parent / "github-standard.json"

GREEN = "\033[1;32m"
YELLOW = "\033[1;33m"
RED = "\033[1;31m"
NC = "\033[0m"


def log_info(msg: str) -> None:
    print(f"{GREEN}[INFO]{NC}  {msg}")


def log_warn(msg: str) -> None:
    print(f"{YELLOW}[WARN]{NC}  {msg}")


def log_err(msg: str) -> None:
    print(f"{RED}[FAIL]{NC}  {msg}")


class GhApiError(RuntimeError):
    pass


class EntryError(ValueError):
    """A repo's github-standard.json entry can't be resolved to an intended config."""


def gh_api(
    path: str,
    method: str = "GET",
    body: dict | None = None,
    allow_404: bool = False,
) -> dict | list | None:
    """Call `gh api`. Raises GhApiError on failure, a timeout included, unless
    allow_404 and the failure is a 404 (used for the vulnerability-alerts /
    security-fixes on-off endpoints, where 404 means "currently disabled")."""
    cmd = ["gh", "api", "-X", method, path]
    input_data = None
    if body is not None:
        cmd += ["--input", "-"]
        input_data = json.dumps(body)
    try:
        proc = timed_run.run(cmd, input=input_data, timeout=timed_run.API_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise GhApiError(timed_run.timeout_message(method, path)) from e
    if proc.returncode != 0:
        if allow_404 and "HTTP 404" in proc.stderr:
            return None
        raise GhApiError(f"{method} {path} failed: {proc.stderr.strip()}")
    if not proc.stdout.strip():
        return {}
    return json.loads(proc.stdout)


def gh_api_obj(path: str, method: str = "GET", body: dict | None = None) -> dict:
    result = gh_api(path, method=method, body=body)
    assert isinstance(result, dict), f"expected object from {method} {path}, got {type(result)}"
    return result


def gh_api_list(path: str) -> list:
    result = gh_api(path)
    assert isinstance(result, list), f"expected array from GET {path}, got {type(result)}"
    return result


def preflight() -> None:
    try:
        proc = timed_run.run(["gh", "auth", "status"], timeout=timed_run.API_TIMEOUT)
        scopes_proc = timed_run.run(["gh", "api", "-i", "/"], timeout=timed_run.API_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        log_err(f"{e}. Aborting before any writes.")
        sys.exit(1)
    if proc.returncode != 0:
        log_err("gh auth status failed — not logged in. Aborting before any writes.")
        sys.exit(1)
    scopes_line = next(
        (
            line
            for line in scopes_proc.stdout.splitlines()
            if line.lower().startswith("x-oauth-scopes")
        ),
        "",
    )
    if "repo" not in scopes_line:
        log_err(
            f"Active gh token is missing the 'repo' scope "
            f"({scopes_line.strip() or 'no scope header seen'}). "
            "Aborting before any writes — this would otherwise surface as 20 misleading 403s."
        )
        sys.exit(1)


# ── ruleset construction ──────────────────────────────────────────────────


def deep_merge(base: dict, overrides: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in overrides.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = copy.deepcopy(v)
    return out


def get_repo_tier(profiles: dict, repo_cfg: dict) -> str:
    """A repo with an explicit 'branches' map always wants a ruleset (branches
    only exist to configure one). Otherwise tier comes from the repo's profile."""
    if "branches" in repo_cfg:
        return "ruleset"
    profile_name = repo_cfg.get("profile")
    if profile_name is None:
        raise ValueError(f"repo config needs 'profile' or 'branches': {repo_cfg}")
    return profiles[profile_name]["tier"]


def resolve_branch_cfg(profiles: dict, repo_cfg: dict, branch_cfg: dict) -> dict:
    """A branch resolves its profile (branch-level 'profile' wins, else the
    repo-level one, else 'baseline'), then layers the branch's own
    rule_overrides/extra_rules/bypass_actors on top of the profile's — same
    layering build_ruleset then applies on top of defaults.ruleset."""
    profile_name = branch_cfg.get("profile") or repo_cfg.get("profile") or "baseline"
    profile = profiles[profile_name]
    merged = {
        "rule_overrides": deep_merge(
            profile.get("rule_overrides", {}), branch_cfg.get("rule_overrides", {})
        ),
        "extra_rules": profile.get("extra_rules", []) + branch_cfg.get("extra_rules", []),
    }
    bypass = branch_cfg.get("bypass_actors", profile.get("bypass_actors"))
    if bypass is not None:
        merged["bypass_actors"] = bypass
    return merged


def build_ruleset(defaults_ruleset: dict, branch: str, branch_cfg: dict) -> dict:
    rules = copy.deepcopy(defaults_ruleset["rules"])
    overrides = branch_cfg.get("rule_overrides", {})
    for rule in rules:
        if rule["type"] in overrides:
            rule["parameters"] = deep_merge(rule.get("parameters", {}), overrides[rule["type"]])
    rules += copy.deepcopy(branch_cfg.get("extra_rules", []))

    return {
        "name": branch,
        "target": defaults_ruleset["target"],
        "enforcement": defaults_ruleset["enforcement"],
        "bypass_actors": branch_cfg.get("bypass_actors", defaults_ruleset["bypass_actors"]),
        "conditions": {"ref_name": {"include": [f"refs/heads/{branch}"], "exclude": []}},
        "rules": rules,
    }


def intended_rulesets(defaults: dict, profiles: dict, repo_cfg: dict) -> dict[str, dict]:
    """Branch -> the ruleset it should have, for a repo on the `ruleset` tier."""
    branches = repo_cfg.get("branches") or {"main": {}}
    return {
        branch: build_ruleset(
            defaults["ruleset"], branch, resolve_branch_cfg(profiles, repo_cfg, branch_cfg)
        )
        for branch, branch_cfg in branches.items()
    }


def check_entry(defaults: dict, profiles: dict, repo_cfg: object) -> None:
    """Raises EntryError when a repo's entry can't be resolved. Called before the
    first API call for that repo, so a bad entry is never half-applied. It resolves
    the entry with the code the passes use and drops the result: there is no second
    description of the schema to keep in step."""
    if not isinstance(repo_cfg, dict):
        raise EntryError(f"must be an object, got {type(repo_cfg).__name__}")
    if repo_cfg.get("profile") is None and "branches" not in repo_cfg:
        raise EntryError("needs 'profile' or 'branches'")
    try:
        branch_cfgs = (repo_cfg.get("branches") or {}).values()
        # The repo's own profile counts even when every branch names another one.
        for cfg in (repo_cfg, *branch_cfgs):
            name = cfg.get("profile")
            if name is not None and name not in profiles:
                known = ", ".join(key for key in profiles if not key.startswith("_"))
                raise EntryError(f"unknown profile {name!r} (known: {known})")
        deep_merge(defaults["settings"], repo_cfg.get("settings_overrides", {}))
        deep_merge(defaults["actions"], repo_cfg.get("actions_overrides", {}))
        if get_repo_tier(profiles, repo_cfg) == "ruleset":
            for ruleset in intended_rulesets(defaults, profiles, repo_cfg).values():
                normalize(ruleset)
    except EntryError:
        raise
    except Exception as e:  # whatever shape the resolving code trips over
        raise EntryError(f"can't be resolved: {type(e).__name__}: {e}") from e


def ruleset_diff(intended: dict, current: dict) -> list[str]:
    """Dotted paths where two normalized rulesets differ, intended vs. current.

    Purely diagnostic: `normalize` already kills ordering noise, so anything left is
    real — but "drift detected" alone doesn't say what, and the usual cause is GitHub
    adding a rule parameter the config never declared (it returns the new key with a
    default, an undeclared key can never match, and the audit then reports drift
    forever). Naming the path turns that from a hand-rolled bisect into one line of
    output. Paths present on only one side are reported as such rather than skipped —
    that asymmetry *is* the signature of a newly-added parameter."""
    out: list[str] = []

    def walk(a: object, b: object, path: str) -> None:
        if type(a) is not type(b):
            out.append(f"{path}: {type(a).__name__} vs {type(b).__name__}")
        elif isinstance(a, dict):
            assert isinstance(b, dict)
            for k in sorted(set(a) | set(b)):
                if k not in a:
                    out.append(f"{path}.{k}: only on GitHub ({b[k]!r})")
                elif k not in b:
                    out.append(f"{path}.{k}: only in config ({a[k]!r})")
                else:
                    walk(a[k], b[k], f"{path}.{k}")
        elif isinstance(a, list) and path.endswith(".required_status_checks"):
            assert isinstance(b, list)
            # keyed by context: a per-job list -> single pinned `CI` migration should
            # name the contexts added/removed and any integration_id mismatch, not
            # just "2 item(s) vs 1".
            ma = {c["context"]: c for c in a}
            mb = {c["context"]: c for c in b}
            for ctx in sorted(set(ma) | set(mb)):
                if ctx not in mb:
                    out.append(f"{path}[{ctx}]: only in config ({ma[ctx]!r})")
                elif ctx not in ma:
                    out.append(f"{path}[{ctx}]: only on GitHub ({mb[ctx]!r})")
                else:
                    walk(ma[ctx], mb[ctx], f"{path}[{ctx}]")
        elif isinstance(a, list):
            assert isinstance(b, list)
            if len(a) != len(b):
                out.append(f"{path}: {len(a)} item(s) in config vs {len(b)} on GitHub")
            else:
                for i, (x, y) in enumerate(zip(a, b, strict=True)):
                    walk(x, y, f"{path}[{i}]")
        elif a != b:
            out.append(f"{path}: config={a!r} GitHub={b!r}")

    walk(intended, current, "")
    return out


def normalize(ruleset: dict) -> dict:
    """Order-insensitive canonical form, for comparing intended vs. what
    GitHub returns. GitHub returns rules/bypass_actors/checks in its own
    order — a naive dict/list compare would report permanent phantom drift."""
    r = copy.deepcopy(ruleset)

    def sort_key(rule: dict) -> str:
        return json.dumps(rule, sort_keys=True)

    r["rules"] = sorted(r.get("rules", []), key=sort_key)
    for rule in r["rules"]:
        params = rule.get("parameters")
        if isinstance(params, dict) and "required_status_checks" in params:
            params["required_status_checks"] = sorted(
                params["required_status_checks"],
                key=lambda c: (c["context"], c.get("integration_id", -1)),
            )
        if isinstance(params, dict) and "required_reviewers" in params:
            params["required_reviewers"] = sorted(params["required_reviewers"], key=json.dumps)
    r["bypass_actors"] = sorted(r.get("bypass_actors", []), key=sort_key)
    r["conditions"]["ref_name"]["include"] = sorted(r["conditions"]["ref_name"]["include"])
    r["conditions"]["ref_name"]["exclude"] = sorted(r["conditions"]["ref_name"]["exclude"])
    return {
        "name": r["name"],
        "target": r["target"],
        "enforcement": r["enforcement"],
        "bypass_actors": r["bypass_actors"],
        "conditions": r["conditions"],
        "rules": r["rules"],
    }


# ── per-repo passes ─────────────────────────────────────────────────────────


def sync_settings(org: str, repo: str, defaults: dict, repo_cfg: dict, apply: bool) -> bool:
    """Returns True if anything changed (or would change)."""
    intended = deep_merge(defaults["settings"], repo_cfg.get("settings_overrides", {}))
    current = gh_api_obj(f"repos/{org}/{repo}")
    diff = {k: v for k, v in intended.items() if current.get(k) != v}
    if not diff:
        log_info(f"{repo} settings — up to date")
        return False
    log_warn(f"{repo} settings — drift: {diff}")
    if apply:
        gh_api(f"repos/{org}/{repo}", method="PATCH", body=diff)
        log_info(f"{repo} settings — applied")
    return True


def sync_security(org: str, repo: str, defaults: dict, apply: bool) -> bool:
    sec = defaults["security"]
    changed = False
    repo_obj = gh_api_obj(f"repos/{org}/{repo}")
    is_public = not repo_obj.get("private", True)

    # vulnerability alerts: 204 = enabled, 404 = disabled. Any other failure raises:
    # it says nothing about the setting, so it must not lead to a write.
    va_on = gh_api(f"repos/{org}/{repo}/vulnerability-alerts", allow_404=True) is not None
    if sec["vulnerability_alerts"] and not va_on:
        changed = True
        log_warn(f"{repo} security — vulnerability alerts disabled, want enabled")
        if apply:
            gh_api(f"repos/{org}/{repo}/vulnerability-alerts", method="PUT")

    # unlike vulnerability-alerts, this endpoint returns 200 with a JSON body
    # ({"enabled": bool, "paused": bool}) when it is off too, so the on/off state
    # must come from the body. A 404 also means disabled.
    asf = gh_api(f"repos/{org}/{repo}/automated-security-fixes", allow_404=True)
    asf_on = isinstance(asf, dict) and asf.get("enabled", False)
    if sec["automated_security_fixes"] and not asf_on:
        changed = True
        log_warn(f"{repo} security — automated security fixes disabled, want enabled")
        if apply:
            gh_api(f"repos/{org}/{repo}/automated-security-fixes", method="PUT")

    # private repos: needs GHAS, skip entirely — not an error, not drift.
    if sec["secret_scanning"] == "public-only" and is_public:
        sa = repo_obj.get("security_and_analysis") or {}
        ss_status = (sa.get("secret_scanning") or {}).get("status")
        pp_status = (sa.get("secret_scanning_push_protection") or {}).get("status")
        want = {}
        if ss_status != "enabled":
            want["secret_scanning"] = {"status": "enabled"}
        if pp_status != "enabled":
            want["secret_scanning_push_protection"] = {"status": "enabled"}
        if want:
            changed = True
            log_warn(f"{repo} security — secret scanning drift: {list(want)}")
            if apply:
                gh_api(
                    f"repos/{org}/{repo}",
                    method="PATCH",
                    body={"security_and_analysis": want},
                )

    if not changed:
        log_info(f"{repo} security — up to date")
    elif apply:
        log_info(f"{repo} security — applied")
    return changed


def ci_runners_drift(intended: list[str], current: str | None) -> str | None:
    """None when the CI_RUNNERS Actions variable already matches `intended`;
    otherwise a short reason string for the log line. `current` is the raw
    variable value from the API (a JSON-encoded string) or None if the
    variable doesn't exist. Compares parsed JSON, not raw text, so
    `["a","b"]` and `["a", "b"]` are treated as equal, and a variable that
    holds non-JSON garbage is reported rather than crashing the audit."""
    if current is None:
        return f"unset, want {json.dumps(intended)}"
    try:
        current_parsed = json.loads(current)
    except json.JSONDecodeError:
        return f"current value isn't valid JSON ({current!r}), want {json.dumps(intended)}"
    if current_parsed != intended:
        return f"config={json.dumps(intended)}, GitHub={json.dumps(current_parsed)}"
    return None


def sync_ci_runners(org: str, repo: str, repo_cfg: dict, apply: bool) -> bool:
    """Audits/applies the CI_RUNNERS Actions variable (see README § CI runners and
    templates/copier/.github/workflows/ci.yml.jinja) that switches a repo's CI
    between GitHub-hosted and self-hosted runners. Absent `ci_runners` in repo_cfg
    means unmanaged — this never auto-unsets a variable a repo set by hand, and a
    repo simply not needing the self-hosted fallback shouldn't have to declare an
    empty list to say so."""
    intended = repo_cfg.get("ci_runners")
    if intended is None:
        return False

    existing = gh_api(f"repos/{org}/{repo}/actions/variables/CI_RUNNERS", allow_404=True)
    assert existing is None or isinstance(existing, dict), (
        f"expected object or None from GET .../variables/CI_RUNNERS, got {type(existing)}"
    )
    current_value = existing["value"] if existing else None
    drift = ci_runners_drift(intended, current_value)
    if drift is None:
        log_info(f"{repo} CI_RUNNERS — up to date")
        return False

    log_warn(f"{repo} CI_RUNNERS — drift: {drift}")
    if apply:
        body = {"name": "CI_RUNNERS", "value": json.dumps(intended)}
        if existing is None:
            gh_api(f"repos/{org}/{repo}/actions/variables", method="POST", body=body)
        else:
            gh_api(f"repos/{org}/{repo}/actions/variables/CI_RUNNERS", method="PATCH", body=body)
        log_info(f"{repo} CI_RUNNERS — applied")
    return True


def sync_fork_pr_approval(org: str, repo: str, defaults: dict, repo_cfg: dict, apply: bool) -> bool:
    """Audits/applies "Approval for running fork pull request workflows from
    contributors" (see docs/github-standard.md § The baseline). Public repos only:
    private repos govern fork PR workflows through a separate policy
    (fork-pr-workflows-private-repos) that this script doesn't manage, so they're
    skipped — not an error, not drift."""
    actions = deep_merge(defaults["actions"], repo_cfg.get("actions_overrides", {}))
    intended = actions["fork_pr_contributor_approval"]
    repo_obj = gh_api_obj(f"repos/{org}/{repo}")
    if repo_obj.get("private", True):
        log_info(f"{repo} fork PR approval — private repo, skipped (public-only setting)")
        return False

    path = f"repos/{org}/{repo}/actions/permissions/fork-pr-contributor-approval"
    current = gh_api_obj(path).get("approval_policy")
    if current == intended:
        log_info(f"{repo} fork PR approval — up to date")
        return False

    log_warn(f"{repo} fork PR approval — drift: config={intended!r} GitHub={current!r}")
    if apply:
        gh_api(path, method="PUT", body={"approval_policy": intended})
        log_info(f"{repo} fork PR approval — applied")
    return True


def sync_ruleset(
    org: str, repo: str, defaults: dict, profiles: dict, repo_cfg: dict, apply: bool
) -> bool:
    changed = False
    rulesets = intended_rulesets(defaults, profiles, repo_cfg)
    existing = gh_api_list(f"repos/{org}/{repo}/rulesets")
    existing_by_name = {r["name"]: r for r in existing}

    for branch, intended in rulesets.items():
        intended_norm = normalize(intended)

        if branch not in existing_by_name:
            changed = True
            log_warn(f"{repo}/{branch} ruleset — MISSING, will create")
            if apply:
                gh_api(f"repos/{org}/{repo}/rulesets", method="POST", body=intended)
                log_info(f"{repo}/{branch} ruleset — created")
            continue

        current = gh_api_obj(f"repos/{org}/{repo}/rulesets/{existing_by_name[branch]['id']}")
        current_norm = normalize(current)
        if current_norm == intended_norm:
            log_info(f"{repo}/{branch} ruleset — up to date")
            continue

        changed = True
        detail = "; ".join(ruleset_diff(intended_norm, current_norm)) or "unknown"
        log_warn(f"{repo}/{branch} ruleset — drift detected: {detail}")
        if apply:
            gh_api(
                f"repos/{org}/{repo}/rulesets/{existing_by_name[branch]['id']}",
                method="PUT",
                body=intended,
            )
            log_info(f"{repo}/{branch} ruleset — applied")

    # Report legacy-named rulesets this config doesn't manage. Never
    # auto-rename — a rename is a one-time manual step (see docs).
    managed = set(rulesets)
    for name in existing_by_name:
        if name not in managed:
            log_warn(
                f"{repo} — unmanaged ruleset named '{name}' exists "
                f"(id {existing_by_name[name]['id']}). Rename it to match a branch key "
                f"({sorted(managed)}) to bring it under management, or leave it if intentional."
            )

    return changed


# ── driver ───────────────────────────────────────────────────────────────


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("repo", nargs="?", help="Only audit/apply this one repo.")
    parser.add_argument(
        "--apply", action="store_true", help="Actually write. Without it, dry run only."
    )
    args = parser.parse_args()

    config = json.loads(CONFIG_PATH.read_text())
    org = config["org"]
    defaults = config["defaults"]
    profiles = config["profiles"]
    # `_comment` keys aren't repos (sync.load_repos drops them too).
    repos = {name: cfg for name, cfg in config["repos"].items() if not name.startswith("_")}

    if args.repo:
        if args.repo not in repos:
            log_err(f"'{args.repo}' is not in {CONFIG_PATH.name} — nothing to do.")
            return 1
        repos = {args.repo: repos[args.repo]}

    preflight()

    if args.apply:
        log_info(f"Applying baseline to {len(repos)} repo(s).")
    else:
        log_info(
            f"Dry run over {len(repos)} repo(s) — nothing will be written. Re-run with --apply."
        )

    any_changed = False
    any_failed = False
    for repo, repo_cfg in repos.items():
        try:
            check_entry(defaults, profiles, repo_cfg)
            c1 = sync_settings(org, repo, defaults, repo_cfg, args.apply)
            c2 = sync_security(org, repo, defaults, args.apply)
            c3 = False
            if get_repo_tier(profiles, repo_cfg) == "ruleset":
                c3 = sync_ruleset(org, repo, defaults, profiles, repo_cfg, args.apply)
            c4 = sync_ci_runners(org, repo, repo_cfg, args.apply)
            c5 = sync_fork_pr_approval(org, repo, defaults, repo_cfg, args.apply)
            if c1 or c2 or c3 or c4 or c5:
                any_changed = True
        except EntryError as e:
            any_failed = True
            log_warn(f"{repo} — bad entry in {CONFIG_PATH.name}: {e}. Skipping this repo")
        except GhApiError as e:
            any_failed = True
            log_warn(f"{repo} — {e}, skipping rest of this repo")
        # The per-repo boundary, as in sync.sync_repo: one repo's failure must not stop
        # the others. Ctrl-C isn't an Exception, so it still stops the run.
        except Exception as e:  # noqa: BLE001 - per-repo boundary, reported below
            any_failed = True
            log_warn(f"{repo} — {type(e).__name__}: {e}, skipping rest of this repo")

    if any_changed and not args.apply:
        log_info("Re-run with --apply to write these changes.")
    if any_failed:
        log_warn("One or more repos failed — see warnings above.")
        return 1
    if not any_changed:
        log_info("Everything already in sync.")
    elif args.apply:
        log_info("Done.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
