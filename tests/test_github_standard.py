import json
import subprocess

import pytest
from conftest import REPO_ROOT, import_module_from_path

import timed_run

gh = import_module_from_path("github_standard", REPO_ROOT / "github-standard.py")


def test_deep_merge_overrides_scalar():
    base = {"a": 1, "b": {"c": 2, "d": 3}}
    overrides = {"a": 9, "b": {"c": 8}}
    assert gh.deep_merge(base, overrides) == {"a": 9, "b": {"c": 8, "d": 3}}


def test_deep_merge_does_not_mutate_inputs():
    base = {"a": {"b": 1}}
    overrides = {"a": {"c": 2}}
    result = gh.deep_merge(base, overrides)
    assert result == {"a": {"b": 1, "c": 2}}
    assert base == {"a": {"b": 1}}
    assert overrides == {"a": {"c": 2}}


def test_get_repo_tier_branches_key_forces_ruleset():
    profiles = {"hobby": {"tier": "no-ruleset"}}
    repo_cfg = {"profile": "hobby", "branches": {"main": {}}}
    assert gh.get_repo_tier(profiles, repo_cfg) == "ruleset"


def test_get_repo_tier_falls_back_to_profile():
    profiles = {"baseline": {"tier": "ruleset"}}
    repo_cfg = {"profile": "baseline"}
    assert gh.get_repo_tier(profiles, repo_cfg) == "ruleset"


def test_resolve_branch_cfg_layers_profile_then_branch():
    profiles = {
        "baseline": {
            "rule_overrides": {"pull_request": {"required_approving_review_count": 0}},
            "extra_rules": [{"type": "deletion"}],
            "bypass_actors": [],
        }
    }
    repo_cfg = {"profile": "baseline"}
    branch_cfg = {"rule_overrides": {"pull_request": {"required_approving_review_count": 1}}}
    resolved = gh.resolve_branch_cfg(profiles, repo_cfg, branch_cfg)
    assert resolved["rule_overrides"]["pull_request"]["required_approving_review_count"] == 1
    assert resolved["extra_rules"] == [{"type": "deletion"}]
    assert resolved["bypass_actors"] == []


def test_build_ruleset_applies_overrides_and_extra_rules():
    defaults_ruleset = {
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "rules": [{"type": "pull_request", "parameters": {"required_approving_review_count": 0}}],
    }
    branch_cfg = {
        "rule_overrides": {"pull_request": {"required_approving_review_count": 1}},
        "extra_rules": [{"type": "deletion"}],
    }
    built = gh.build_ruleset(defaults_ruleset, "main", branch_cfg)
    assert built["name"] == "main"
    assert built["conditions"]["ref_name"]["include"] == ["refs/heads/main"]
    pr_rule = next(r for r in built["rules"] if r["type"] == "pull_request")
    assert pr_rule["parameters"]["required_approving_review_count"] == 1
    assert {"type": "deletion"} in built["rules"]


def test_normalize_is_order_insensitive():
    ruleset_a = {
        "name": "main",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [{"actor_id": 2}, {"actor_id": 1}],
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [
            {"type": "deletion"},
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "b"}, {"context": "a"}]},
            },
        ],
    }
    ruleset_b = {
        "name": "main",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [{"actor_id": 1}, {"actor_id": 2}],
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": [{"context": "a"}, {"context": "b"}]},
            },
            {"type": "deletion"},
        ],
    }
    assert gh.normalize(ruleset_a) == gh.normalize(ruleset_b)


def _ruleset(pr_params: dict) -> dict:
    return {
        "name": "main",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [{"type": "pull_request", "parameters": pr_params}],
    }


def test_ruleset_diff_names_a_parameter_github_added():
    """The phantom-drift signature: GitHub returns a pull_request parameter the config
    never declared, so the audit can never converge. The differ must name the exact path
    rather than leaving 'drift detected' to be bisected by hand."""
    declared = {"required_approving_review_count": 0}
    intended = gh.normalize(_ruleset(declared))
    current = gh.normalize(
        _ruleset({**declared, "require_extra_approval_for_unattributed_changes": True})
    )

    diff = gh.ruleset_diff(intended, current)

    assert len(diff) == 1
    assert "require_extra_approval_for_unattributed_changes" in diff[0]
    assert "only on GitHub" in diff[0]


def test_ruleset_diff_empty_when_identical():
    ruleset = gh.normalize(_ruleset({"required_approving_review_count": 0}))
    assert gh.ruleset_diff(ruleset, ruleset) == []


def test_ruleset_diff_reports_changed_scalar():
    intended = gh.normalize(_ruleset({"required_approving_review_count": 0}))
    current = gh.normalize(_ruleset({"required_approving_review_count": 1}))

    diff = gh.ruleset_diff(intended, current)

    assert len(diff) == 1
    assert "required_approving_review_count" in diff[0]
    assert "config=0" in diff[0] and "GitHub=1" in diff[0]


def test_ci_runners_drift_reports_when_unset():
    assert gh.ci_runners_drift(["self-hosted", "linux", "x64"], None) is not None


def test_ci_runners_drift_none_when_matching():
    assert (
        gh.ci_runners_drift(["self-hosted", "linux", "x64"], '["self-hosted","linux","x64"]')
        is None
    )


def test_ci_runners_drift_ignores_whitespace_differences():
    """Compares parsed JSON, not raw text — a variable set with spaces after commas
    (e.g. by hand via the gh CLI) shouldn't read as perpetual drift."""
    assert (
        gh.ci_runners_drift(["self-hosted", "linux", "x64"], '["self-hosted", "linux", "x64"]')
        is None
    )


def test_ci_runners_drift_reports_changed_list():
    diff = gh.ci_runners_drift(["self-hosted", "linux", "x64"], '["ubuntu-latest"]')
    assert diff is not None
    assert "ubuntu-latest" in diff
    assert "self-hosted" in diff


def test_ci_runners_drift_reports_invalid_json():
    diff = gh.ci_runners_drift(["self-hosted", "linux", "x64"], "not json")
    assert diff is not None
    assert "not json" in diff


def test_example_config_declares_every_baseline_pull_request_parameter():
    """Regression guard for the phantom: the example config is what every real config is
    copied from, so an undeclared parameter there propagates the never-converging audit
    to each new repo."""
    example = json.loads((REPO_ROOT / "github-standard.example.json").read_text())
    rules = example["defaults"]["ruleset"]["rules"]
    pr_params = next(r for r in rules if r["type"] == "pull_request")["parameters"]
    assert "require_extra_approval_for_unattributed_changes" in pr_params


def _checks_ruleset(checks: list[dict]) -> dict:
    return {
        "name": "main",
        "target": "branch",
        "enforcement": "active",
        "bypass_actors": [],
        "conditions": {"ref_name": {"include": ["refs/heads/main"], "exclude": []}},
        "rules": [
            {
                "type": "required_status_checks",
                "parameters": {"required_status_checks": checks},
            }
        ],
    }


PINNED = {"context": "CI", "integration_id": 15368}


def test_ruleset_diff_integration_id_identical_is_clean():
    r = gh.normalize(_checks_ruleset([PINNED]))
    assert gh.ruleset_diff(r, gh.normalize(_checks_ruleset([dict(PINNED)]))) == []


def test_ruleset_diff_names_integration_id_missing_on_github():
    intended = gh.normalize(_checks_ruleset([PINNED]))
    current = gh.normalize(_checks_ruleset([{"context": "CI"}]))
    diff = gh.ruleset_diff(intended, current)
    assert len(diff) == 1
    assert "integration_id" in diff[0] and "only in config" in diff[0]


def test_ruleset_diff_per_job_to_single_ci_names_added_and_removed_contexts():
    intended = gh.normalize(_checks_ruleset([PINNED]))
    current = gh.normalize(_checks_ruleset([{"context": "Lint Python"}, {"context": "Tests"}]))
    diff = gh.ruleset_diff(intended, current)
    assert any("[CI]" in d and "only in config" in d for d in diff)
    assert any("[Lint Python]" in d and "only on GitHub" in d for d in diff)
    assert any("[Tests]" in d and "only on GitHub" in d for d in diff)


def test_normalize_orders_same_context_by_integration_id():
    a = gh.normalize(_checks_ruleset([{"context": "x", "integration_id": 2}, {"context": "x"}]))
    b = gh.normalize(_checks_ruleset([{"context": "x"}, {"context": "x", "integration_id": 2}]))
    assert a == b


def test_example_config_pins_ci_integration_id():
    example = json.loads((REPO_ROOT / "github-standard.example.json").read_text())
    branches = example["repos"]["my-repo-with-ci"]["branches"]
    rule = branches["main"]["extra_rules"][0]
    assert rule["parameters"]["required_status_checks"] == [PINNED]


FORK_PATH = "repos/o/r/actions/permissions/fork-pr-contributor-approval"
ACTIONS_DEFAULTS = {"actions": {"fork_pr_contributor_approval": "all_external_contributors"}}


def _fake_gh_api(monkeypatch, *, private: bool, current_policy: str) -> list[tuple]:
    """Routes gh_api by path and records every call, so a test can assert which
    endpoints were hit and what (if anything) was written."""
    calls: list[tuple] = []

    def fake(path, method="GET", body=None, allow_404=False):
        calls.append((method, path, body))
        if path == "repos/o/r":
            return {"private": private}
        if path == FORK_PATH and method == "GET":
            return {"approval_policy": current_policy}
        return {}

    monkeypatch.setattr(gh, "gh_api", fake)
    return calls


def test_fork_pr_approval_applies_default_on_public_repo(monkeypatch):
    calls = _fake_gh_api(monkeypatch, private=False, current_policy="first_time_contributors")
    assert gh.sync_fork_pr_approval("o", "r", ACTIONS_DEFAULTS, {}, apply=True) is True
    puts = [c for c in calls if c[0] == "PUT"]
    assert puts == [("PUT", FORK_PATH, {"approval_policy": "all_external_contributors"})]


def test_fork_pr_approval_dry_run_reports_drift_without_writing(monkeypatch):
    calls = _fake_gh_api(monkeypatch, private=False, current_policy="first_time_contributors")
    assert gh.sync_fork_pr_approval("o", "r", ACTIONS_DEFAULTS, {}, apply=False) is True
    assert not [c for c in calls if c[0] != "GET"]


def test_fork_pr_approval_skips_private_repo(monkeypatch):
    """Private repos use a separate, unmanaged fork-PR policy: the endpoint is never
    touched, and the skip isn't drift."""
    calls = _fake_gh_api(monkeypatch, private=True, current_policy="first_time_contributors")
    assert gh.sync_fork_pr_approval("o", "r", ACTIONS_DEFAULTS, {}, apply=True) is False
    assert all(path != FORK_PATH for _, path, _ in calls)


def test_fork_pr_approval_repo_override_wins(monkeypatch):
    calls = _fake_gh_api(monkeypatch, private=False, current_policy="all_external_contributors")
    repo_cfg = {"actions_overrides": {"fork_pr_contributor_approval": "first_time_contributors"}}
    assert gh.sync_fork_pr_approval("o", "r", ACTIONS_DEFAULTS, repo_cfg, apply=True) is True
    puts = [c for c in calls if c[0] == "PUT"]
    assert puts == [("PUT", FORK_PATH, {"approval_policy": "first_time_contributors"})]


def test_fork_pr_approval_noop_when_already_matching(monkeypatch):
    calls = _fake_gh_api(monkeypatch, private=False, current_policy="all_external_contributors")
    assert gh.sync_fork_pr_approval("o", "r", ACTIONS_DEFAULTS, {}, apply=True) is False
    assert not [c for c in calls if c[0] != "GET"]


def test_example_config_requires_approval_for_all_external_contributors():
    example = json.loads((REPO_ROOT / "github-standard.example.json").read_text())
    actions = example["defaults"]["actions"]
    assert actions["fork_pr_contributor_approval"] == "all_external_contributors"


# ── main(): one bad repo or one stuck call doesn't end the run ────────────────


class FakeGh:
    """The `gh` command: private repos already on the baseline, except for what a test
    puts in `answers`, as (method, path) -> response body, HTTP error status or
    TIMEOUT."""

    TIMEOUT = "timeout"

    def __init__(self) -> None:
        self.answers: dict[tuple[str, str], object] = {}
        self.calls: list[tuple[str, str]] = []

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.calls if call[0] != "GET"]

    def touched(self, repo: str) -> bool:
        return any(f"/{repo}" in path for _, path in self.calls)

    def __call__(self, cmd, *, timeout, input=None):
        if cmd[1:] == ["auth", "status"] or cmd[2] == "-i":
            call = ("GET", " ".join(cmd[1:]))
            default = "X-Oauth-Scopes: repo, workflow"
        else:
            _gh, _api, _x, method, path, *_ = cmd
            call = (method, path)
            default = json.dumps(self._baseline(method, path))
            self.calls.append(call)
        answer = self.answers.get(call)
        if answer == self.TIMEOUT:
            raise timed_run.CommandTimeout(cmd, timeout, stderr="")
        if isinstance(answer, int):
            return subprocess.CompletedProcess(cmd, 1, "", f"gh: refused (HTTP {answer})")
        return subprocess.CompletedProcess(
            cmd, 0, default if answer is None else json.dumps(answer), ""
        )

    def _baseline(self, method: str, path: str) -> object:
        if path.endswith("/automated-security-fixes"):
            return {"enabled": True}
        if path.endswith("/rulesets"):
            return []
        return {"private": True, "allow_auto_merge": True}


CONFIG = {
    "org": "o",
    "defaults": {
        "settings": {"allow_auto_merge": True},
        "security": {
            "vulnerability_alerts": True,
            "automated_security_fixes": True,
            "secret_scanning": "public-only",
        },
        "actions": {"fork_pr_contributor_approval": "all_external_contributors"},
        "ruleset": {"target": "branch", "enforcement": "active", "bypass_actors": [], "rules": []},
    },
    "profiles": {"_comment": "x", "hobby": {"tier": "settings"}, "baseline": {"tier": "ruleset"}},
}
VULNERABILITY_ALERTS = "repos/o/first/vulnerability-alerts"
SECURITY_FIXES = "repos/o/first/automated-security-fixes"


@pytest.fixture
def fake_gh(monkeypatch):
    fake = FakeGh()
    monkeypatch.setattr(timed_run, "run", fake)
    return fake


@pytest.fixture
def audit(fake_gh, tmp_path, monkeypatch, capsys):
    """Runs main() over `first` (the entry given) and `second` (a good one)."""

    def run(*flags: str, first: object = None, **extra: object) -> tuple[int, str]:
        first = {"profile": "hobby"} if first is None else first
        repos = {"first": first, "second": {"profile": "hobby"}, **extra}
        config = tmp_path / "github-standard.json"
        config.write_text(json.dumps({**CONFIG, "repos": repos}))
        monkeypatch.setattr(gh, "CONFIG_PATH", config)
        monkeypatch.setattr("sys.argv", ["github-standard.py", *flags])
        return gh.main(), capsys.readouterr().out

    return run


@pytest.mark.parametrize(
    ("entry", "problem"),
    [
        pytest.param({}, "needs 'profile' or 'branches'", id="no-profile"),
        pytest.param(
            {"profile": "hoby"},
            "unknown profile 'hoby' (known: hobby, baseline)",
            id="misspelled-profile",
        ),
        pytest.param(
            {"branches": {"main": {"profile": "bselin"}}},
            "unknown profile 'bselin'",
            id="misspelled-branch-profile",
        ),
        pytest.param(
            {"profile": "hoby", "branches": {"main": {"profile": "baseline"}}},
            "unknown profile 'hoby'",
            id="misspelled-repo-profile-its-branch-overrides",
        ),
        pytest.param(["hobby"], "must be an object, got list", id="not-an-object"),
        pytest.param(
            {"profile": "hobby", "settings_overrides": ["x"]},
            "can't be resolved: AttributeError",
            id="malformed-override",
        ),
        pytest.param(
            {
                "branches": {
                    "main": {
                        "extra_rules": [
                            {
                                "type": "required_status_checks",
                                "parameters": {"required_status_checks": [{"contxt": "CI"}]},
                            }
                        ]
                    }
                }
            },
            "can't be resolved: KeyError: 'context'",
            id="check-without-a-context",
        ),
    ],
)
def test_a_bad_entry_is_reported_untouched_and_the_next_repo_is_audited(
    audit, fake_gh, entry, problem
):
    code, out = audit("--apply", first=entry)

    assert code == 1
    assert f"first — bad entry in github-standard.json: {problem}" in out
    assert not fake_gh.touched("first")
    assert "second settings — up to date" in out


def test_a_comment_among_the_repos_is_not_a_repo(audit):
    code, out = audit(_comment="why these repos")
    assert code == 0
    assert "Dry run over 2 repo(s)" in out


def test_a_timed_out_write_has_an_unknown_outcome_and_ends_that_repo(audit, fake_gh):
    fake_gh.answers["GET", "repos/o/first"] = {"private": True, "allow_auto_merge": False}
    fake_gh.answers["PATCH", "repos/o/first"] = FakeGh.TIMEOUT

    code, out = audit("--apply")

    assert code == 1
    assert "first — PATCH repos/o/first timed out after 60s; the outcome is unknown" in out
    assert "first settings — applied" not in out
    assert not [path for _, path in fake_gh.calls if path == VULNERABILITY_ALERTS]
    assert "second settings — up to date" in out
    assert "already in sync" not in out
    assert "Done." not in out


@pytest.mark.parametrize("path", [VULNERABILITY_ALERTS, SECURITY_FIXES])
@pytest.mark.parametrize("answer", [FakeGh.TIMEOUT, 403, 502])
def test_a_security_read_that_fails_is_not_read_as_disabled(audit, fake_gh, path, answer):
    fake_gh.answers["GET", path] = answer

    code, out = audit("--apply")

    assert code == 1
    assert f"first — GET {path}" in out
    assert "disabled, want enabled" not in out
    assert fake_gh.writes == []
    assert "second security — up to date" in out


@pytest.mark.parametrize(
    ("path", "answer"),
    [(VULNERABILITY_ALERTS, 404), (SECURITY_FIXES, 404), (SECURITY_FIXES, {"enabled": False})],
)
def test_a_disabled_security_feature_is_turned_on(audit, fake_gh, path, answer):
    fake_gh.answers["GET", path] = answer

    code, out = audit("--apply")

    assert code == 0
    assert fake_gh.writes == [("PUT", path)]
    assert "first security — applied" in out


@pytest.mark.parametrize("call", ["auth status", "api -i /"])
def test_a_preflight_timeout_stops_before_any_repo(audit, fake_gh, capsys, call):
    fake_gh.answers["GET", call] = FakeGh.TIMEOUT

    with pytest.raises(SystemExit) as e:
        audit("--apply")

    assert e.value.code == 1
    assert (
        f"`gh {call}` timed out after 60s. Aborting before any writes." in capsys.readouterr().out
    )
    assert fake_gh.calls == []


def test_an_unexpected_error_is_that_repos_failure(audit, fake_gh):
    fake_gh.answers["GET", "repos/o/first"] = ["not", "an", "object"]

    code, out = audit()

    assert code == 1
    assert "first — AssertionError: expected object from GET repos/o/first" in out
    assert "second settings — up to date" in out
