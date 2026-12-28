"""sync.py --apply: sync PRs, through sync_pr.github() replaced by an in-memory GitHub.

The sync results are real (scratch git repos, `copier update`); only the GitHub
REST/GraphQL calls are faked. FakeGitHub implements just the endpoints sync_pr
uses and enforces what GitHub would (a missing ref is a 422, createCommitOnBranch
checks expectedHeadOid), so a wrong request fails here.
"""

import json

import pytest
from conftest import (
    CACHE_PIN,
    CACHE_PIN_B,
    CACHE_PIN_C,
    CI,
    ZIZMOR,
    ZIZMOR_NEXT,
    commit_all,
    edit,
    edit_template,
    git,
    rendered,
    time_out,
)

import sync
import sync_pr
import timed_run
from sync_pr import SCRATCH_BRANCH, SYNC_BRANCH, GitHubError, GitHubTimeout

# The real seams, taken before conftest's autouse guard replaces them.
REAL_GITHUB, REAL_TOKEN_SCOPES = sync_pr.github, sync_pr.token_scopes


@pytest.fixture
def config(tmp_path):
    def write(*repos):
        path = tmp_path / "github-standard.json"
        path.write_text(json.dumps({"org": "org", "repos": {name: {} for name in repos}}))
        return str(path)

    return write


def apply(config_path, capsys):
    code = sync.main(["--apply", "--config", config_path])
    return code, capsys.readouterr().out


def the_pr(fake, repo="repo"):
    (pr,) = fake.pulls[repo]
    return pr


def test_clean_change_opens_a_signed_pr_on_the_default_branch(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    base_sha = git(origin, "rev-parse", "HEAD")
    old_commit = git(template, "rev-parse", "--short", "HEAD~1")
    new_commit = git(template, "rev-parse", "--short", "HEAD")

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert "APPLY" in out
    pr = the_pr(fake)
    assert pr["base"]["ref"] == git(origin, "symbolic-ref", "--short", "HEAD")
    assert pr["head"]["ref"] == SYNC_BRANCH
    assert not pr["draft"]
    assert pr["title"] == f"chore(dev-standards): sync templates to {new_commit}"
    assert f"`{old_commit}`..`{new_commit}`" in pr["body"]
    assert "guidodinello/dev-standards#53" in pr["body"]
    assert f"- `{CI}`" in pr["body"]
    assert f"apply: opened PR: {pr['html_url']}" in out
    # One GitHub-signed commit on top of the default branch, carrying the trailers.
    (commit_call,) = (c for c in fake.calls if c[1] == "graphql")
    assert commit_call[2]["variables"]["input"]["expectedHeadOid"] == base_sha
    commit = fake.commits[fake.refs[("repo", SYNC_BRANCH)]]
    assert commit["parents"] == [base_sha]
    assert ZIZMOR_NEXT in commit["files"][str(CI)]
    assert f"Dev-Standards-Template: {new_commit}" in commit["message"]
    assert f"Dev-Standards-Base: {base_sha}" in commit["message"]
    assert ("repo", SCRATCH_BRANCH) not in fake.refs


def test_conflicts_open_a_draft_listing_the_conflicted_files(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    _, out = apply(config("repo"), capsys)

    pr = the_pr(fake)
    assert pr["draft"]
    assert "do not merge as is" in pr["body"]
    assert f"- `{CI}`" in pr["body"].split("### Conflicts")[1]
    assert "apply: opened draft PR" in out
    assert (
        "<<<<<<< before updating"
        in fake.commits[fake.refs[("repo", SYNC_BRANCH)]]["files"][str(CI)]
    )


def test_without_draft_prs_conflicts_get_a_flagged_normal_pr(onboarded, fake, config, capsys):
    """GitHub Free has no draft PRs on private repos."""
    template, origin = onboarded
    fake.drafts_supported = False
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    pr = the_pr(fake)
    assert not pr["draft"]
    assert pr["title"].startswith("[conflicts] chore(dev-standards): sync templates to ")
    assert "apply: opened [conflicts] PR" in out


def test_resolved_pins_are_listed_in_the_body(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit(origin, CI, CACHE_PIN, CACHE_PIN_B, "dependabot bump")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)  # so ci.yml changes beyond the pin

    apply(config("repo"), capsys)

    body = the_pr(fake)["body"]
    assert "### Pin conflicts resolved to the newer version" in body
    kept = CACHE_PIN_C.split("@")[1]
    assert f"`actions/cache`: repo `{CACHE_PIN_B.split('@')[1]}`" in body
    assert f"→ kept `{kept}`" in body


def test_missing_template_files_are_listed_in_the_body(onboarded, fake, config, capsys):
    template, origin = onboarded
    git(origin, "rm", "-q", ".github/dependabot.yml")
    commit_all(origin, "drop dependabot")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    apply(config("repo"), capsys)

    body = the_pr(fake)["body"]
    assert "- `.github/dependabot.yml`" in body.split("### Template files this repo")[1]


def test_a_pin_only_sync_pr_gets_auto_merge(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, CACHE_PIN, CACHE_PIN_C)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    pr = the_pr(fake)
    assert pr["auto_merge"] == {"merge_method": "squash"}
    assert "turned on auto-merge" in pr["body"]
    assert "(auto-merge on)" in out


def test_a_sync_beyond_pins_gets_no_auto_merge(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    apply(config("repo"), capsys)

    pr = the_pr(fake)
    assert pr["auto_merge"] is None
    assert "auto-merge" not in pr["body"]
    assert not any("AutoMerge" in str(c[2]) for c in fake.calls if c[1] == "graphql")


def test_auto_merge_is_turned_off_when_a_rerun_is_no_longer_pin_only(
    onboarded, fake, config, capsys
):
    template, _ = onboarded
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    apply(config("repo"), capsys)
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    _, out = apply(config("repo"), capsys)

    assert the_pr(fake)["auto_merge"] is None
    assert "auto-merge off (no longer pin-only)" in out


def test_a_refused_auto_merge_still_opens_the_pr(onboarded, fake, config, capsys):
    template, _ = onboarded
    fake.refuse_graphql.add("enablePullRequestAutoMerge")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert the_pr(fake)["auto_merge"] is None
    assert "auto-merge not enabled: auto-merge is not allowed" in out


@pytest.mark.parametrize("template_change", ["none", "answers-only"])
def test_unchanged_and_answers_only_repos_never_touch_github(
    onboarded, fake, config, capsys, template_change
):
    """Nothing to sync, or only `_commit` moved (a template commit that renders
    the same files): no PR, and no GitHub call at all."""
    template, _ = onboarded
    if template_change == "answers-only":
        edit(template, "copier.yml", "# Copier template", "# The Copier template", "comment")

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert fake.calls == []
    assert ("[unchanged] repo" if template_change == "none" else "answers only") in out
    assert "sync PRs: nothing to do" in out


def test_rerun_with_the_same_result_writes_nothing(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    writes_before = len(fake.writes)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert len(fake.writes) == writes_before
    assert len(fake.pulls["repo"]) == 1
    assert "apply: skipped: already up to date" in out


def test_rerun_after_the_template_moved_updates_the_same_pr(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    new_commit = git(template, "rev-parse", "--short", "HEAD")

    _, out = apply(config("repo"), capsys)

    pr = the_pr(fake)
    assert pr["title"].endswith(new_commit)
    assert "apply: updated PR" in out
    commit = fake.commits[fake.refs[("repo", SYNC_BRANCH)]]
    assert commit["parents"] == [git(origin, "rev-parse", "HEAD")]  # rebuilt, not stacked
    assert CACHE_PIN_C in commit["files"][str(CI)] and ZIZMOR_NEXT in commit["files"][str(CI)]


@pytest.mark.parametrize("drafts_supported", [True, False])
def test_a_conflicts_pr_whose_rerun_is_clean_becomes_a_normal_pr(
    onboarded, fake, config, capsys, drafts_supported
):
    template, origin = onboarded
    fake.drafts_supported = drafts_supported
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    edit(origin, CI, "--format=plain .github", "--format=github .github", "edit reverted")

    _, out = apply(config("repo"), capsys)

    pr = the_pr(fake)
    assert not pr["draft"]
    assert not pr["title"].startswith("[conflicts]")
    assert "### Conflicts" not in pr["body"]
    assert "apply: updated PR" in out


def test_a_human_commit_on_the_sync_branch_is_never_overwritten(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    fake.add_commit("repo", SYNC_BRANCH, "fix: resolve the sync conflicts")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    writes_before = len(fake.writes)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert len(fake.writes) == writes_before
    assert f"{SYNC_BRANCH} has a commit sync.py didn't make" in out


def test_a_human_commit_on_a_branch_without_an_open_pr_is_never_overwritten(
    onboarded, fake, config, capsys
):
    """Someone pushes a conflict fix, closes the PR unmerged keeping the branch, and
    the template moves: the next run must not reset the branch."""
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    fake.add_commit("repo", SYNC_BRANCH, "fix: resolve the sync conflicts")
    the_pr(fake)["state"] = "closed"
    human_head = fake.refs[("repo", SYNC_BRANCH)]
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    writes_before = len(fake.writes)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert len(fake.writes) == writes_before
    assert fake.refs[("repo", SYNC_BRANCH)] == human_head
    assert f"{SYNC_BRANCH} has a commit sync.py didn't make (no open PR)" in out


def _replace_head(fake, *, committer="a-human", verified=True, files=None, parents=None):
    """Swap the sync commit for one with the same message (an amend keeps trailers)."""
    ours = fake.head("repo")
    fake.add_commit(
        "repo",
        SYNC_BRANCH,
        ours["message"],
        committer=committer,
        verified=verified,
        parents=parents if parents is not None else ours["parents"],
        files=files if files is not None else {**ours["files"], str(CI): "resolved by hand\n"},
    )


@pytest.mark.parametrize(
    "replacement",
    [
        pytest.param({}, id="amended-locally"),  # human committer, trailers kept
        pytest.param(
            {"committer": "web-flow", "files": {str(CI): "edited\n"}},
            id="github-made-different-content",
        ),
        pytest.param({"committer": "web-flow", "verified": False}, id="unverified"),
    ],
)
def test_a_commit_with_copied_trailers_is_not_taken_for_ours(
    onboarded, fake, config, capsys, replacement
):
    """Trailers alone aren't proof: the head must be GitHub-made, verified, on the
    base commit, with exactly the content the trailers describe."""
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    _replace_head(fake, **replacement)
    head = fake.refs[("repo", SYNC_BRANCH)]
    edit_template(template, CACHE_PIN, CACHE_PIN_C)

    _, out = apply(config("repo"), capsys)

    assert fake.refs[("repo", SYNC_BRANCH)] == head
    assert f"{SYNC_BRANCH} has a commit sync.py didn't make" in out


def test_our_own_commit_without_a_pr_is_reused(onboarded, fake, config, capsys):
    """A run that committed but failed to open the PR: the next run opens it without
    a second commit."""
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.fail_once[("POST", "/pulls")] = GitHubError(502, "Bad Gateway")
    assert apply(config("repo"), capsys)[0] == 1
    head = fake.refs[("repo", SYNC_BRANCH)]

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert fake.refs[("repo", SYNC_BRANCH)] == head  # no new commit
    assert the_pr(fake)["state"] == "open"
    assert "apply: opened PR" in out


# ── fix 2: a failed PR update is repaired by the next run ──


def test_a_failed_pr_update_is_repaired_by_the_next_run(onboarded, fake, config, capsys):
    """The branch moved but PATCHing the PR failed: the next run must not call it
    "already up to date" while the PR shows the old title and body."""
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    new_commit = git(template, "rev-parse", "--short", "HEAD")
    fake.fail_once[("PATCH", "/pulls/1")] = GitHubError(502, "Bad Gateway")
    assert apply(config("repo"), capsys)[0] == 1
    assert not the_pr(fake)["title"].endswith(new_commit)
    commits_before = len(fake.commits)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert the_pr(fake)["title"].endswith(new_commit)
    assert new_commit in the_pr(fake)["body"]
    assert len(fake.commits) == commits_before  # the branch was already right
    assert "apply: updated PR" in out


def test_a_failed_scratch_cleanup_is_not_a_failure(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.fail_once[("DELETE", f"/git/refs/heads/{SCRATCH_BRANCH}")] = GitHubError(502, "x")

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert "apply: opened PR" in out


def test_a_declined_sync_for_the_same_template_commit_is_not_reopened(
    onboarded, fake, config, capsys
):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    the_pr(fake)["state"] = "closed"
    the_pr(fake)["title"] = "chore: renamed by a human"  # matched by trailer, not title

    _, out = apply(config("repo"), capsys)

    assert len(fake.pulls["repo"]) == 1
    assert "closed without merging" in out


def test_a_declined_older_sync_does_not_block_a_newer_template_commit(
    onboarded, fake, config, capsys
):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    the_pr(fake)["state"] = "closed"
    edit_template(template, CACHE_PIN, CACHE_PIN_C)

    _, out = apply(config("repo"), capsys)

    assert [pr["state"] for pr in fake.pulls["repo"]] == ["closed", "open"]
    assert "apply: opened PR" in out


def test_a_failure_in_one_repo_does_not_stop_the_others(onboarded, healthy, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.fail_commit_for.add("repo")

    code, out = apply(config("repo", "healthy"), capsys)

    assert code == 1
    assert "apply: failed: GitHubError: HTTP 502: Bad Gateway" in out
    assert len(fake.pulls["healthy"]) == 1
    assert "sync PRs: 1 failed, 1 opened PR" in out


def test_the_dry_run_never_calls_github(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    assert sync.main(["--config", config("repo")]) == 0
    assert fake.calls == []
    assert "DRY RUN" in capsys.readouterr().out


def test_apply_without_the_workflow_scope_stops_before_any_write(
    onboarded, fake, config, capsys, monkeypatch
):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    monkeypatch.setattr(sync_pr, "token_scopes", lambda: {"repo"})

    assert sync.main(["--apply", "--config", config("repo")]) == 1
    assert fake.calls == []
    assert "gh auth refresh -s workflow" in capsys.readouterr().err


def test_apply_stops_when_the_scope_check_itself_fails(
    onboarded, fake, config, capsys, monkeypatch
):
    """Fail closed: a scope lookup that can't complete is not a pass."""
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    def lookup_failed():
        raise GitHubError(None, "couldn't read gh's token scopes: HTTP 502")

    monkeypatch.setattr(sync_pr, "token_scopes", lookup_failed)

    assert sync.main(["--apply", "--config", config("repo")]) == 1
    assert fake.calls == []
    assert "Stopping before any write" in capsys.readouterr().err


def test_the_compare_link_comes_from_the_template_url(onboarded):
    result = sync.Result(
        "repo",
        sync.Status.CLEAN,
        old_commit="aaaaaaa",
        new_commit="bbbbbbb",
        template_url="https://github.com/guidodinello/dev-standards.git",
    )
    assert (
        "(https://github.com/guidodinello/dev-standards/compare/aaaaaaa...bbbbbbb)"
        in sync_pr.pr_body(result)
    )


@pytest.mark.parametrize(
    "message", ["Draft pull requests are not supported in this repository.", "Validation Failed"]
)
def test_any_422_on_the_draft_falls_back_to_a_conflicts_pr(
    onboarded, fake, config, capsys, message
):
    """Whatever GitHub's wording, a refused draft still gets a (flagged) PR."""
    template, origin = onboarded
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.fail_once[("POST", "/pulls")] = GitHubError(422, message)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert the_pr(fake)["title"].startswith("[conflicts] ")
    assert "apply: opened [conflicts] PR" in out


def test_a_draft_refused_with_a_non_422_is_a_failure(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.fail_once[("POST", "/pulls")] = GitHubError(500, "Server Error")

    code, out = apply(config("repo"), capsys)

    assert code == 1
    assert "apply: failed: GitHubError: HTTP 500: Server Error" in out
    assert "repo" not in fake.pulls


# ── fix 5: file modes ──


def test_a_new_executable_is_reported_by_the_dry_run_and_refused_by_apply(
    onboarded, fake, config, capsys
):
    template, _ = onboarded
    script = template / "templates" / "copier" / "bin" / "check.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\n")
    script.chmod(0o755)
    commit_all(template, "add a script")

    assert sync.main(["--config", config("repo")]) == 0  # the dry run only reports
    out = capsys.readouterr().out
    assert "[clean] repo" in out
    assert "file mode the API commit can't carry (--apply refuses this repo): bin/check.sh" in out

    code, out = apply(config("repo"), capsys)
    assert code == 1
    assert "apply: failed: ValueError" in out
    assert fake.calls == []


# ── fix 3: conflict markers fail CI in any file ──


def test_the_rendered_pre_commit_config_fails_on_conflict_markers_anywhere():
    config = rendered()[".pre-commit-config.yaml"]
    hook = config[config.index("- id: check-merge-conflict") :].split("\n- ")[0]
    assert "args: [--assume-in-merge]" in hook  # outside a git merge it checks nothing


# ── a call that times out: applied on GitHub, but the answer never arrives ──


def assert_unknown_outcome(code, out, fake, lost):
    """The run says it doesn't know, and nothing was written after the lost call."""
    assert code == 1
    assert "apply: failed: GitHubTimeout: " in out
    assert "the outcome is unknown" in out
    method, path, payload = fake.writes[-1]
    assert method == lost[0]
    assert lost[1] in f"{path} {json.dumps(payload)}"


@pytest.mark.parametrize(
    ("lost", "commits_by_the_rerun"),
    [
        pytest.param(("POST", f'"ref": "refs/heads/{SCRATCH_BRANCH}"'), 1, id="scratch-ref"),
        pytest.param(("POST", "createCommitOnBranch"), 1, id="commit"),
        pytest.param(("POST", f'"ref": "refs/heads/{SYNC_BRANCH}"'), 0, id="sync-branch"),
        pytest.param(("POST", f'"head": "{SYNC_BRANCH}"'), 0, id="open-pr"),
    ],
)
def test_a_rerun_finishes_a_first_sync_whose_write_timed_out(
    onboarded, fake, config, capsys, lost, commits_by_the_rerun
):
    template, origin = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.time_out_once.add(lost)
    code, out = apply(config("repo"), capsys)
    assert_unknown_outcome(code, out, fake, lost)
    commits_before = len(fake.commits)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert the_pr(fake)["state"] == "open"
    assert len(fake.commits) == commits_before + commits_by_the_rerun
    assert fake.head("repo")["parents"] == [git(origin, "rev-parse", "HEAD")]


def test_a_timed_out_draft_never_falls_back_to_a_second_pr(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    lost = ("POST", '"draft": true')
    fake.time_out_once.add(lost)

    code, out = apply(config("repo"), capsys)

    assert_unknown_outcome(code, out, fake, lost)
    assert apply(config("repo"), capsys)[0] == 0
    assert the_pr(fake)["draft"]


def test_a_rerun_finishes_a_pr_edit_that_timed_out(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    lost = ("PATCH", "/pulls/1")
    fake.time_out_once.add(lost)
    code, out = apply(config("repo"), capsys)
    assert_unknown_outcome(code, out, fake, lost)
    writes_before = len(fake.writes)

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert "already up to date" in out  # it had been applied
    assert len(fake.writes) == writes_before


def test_a_rerun_corrects_the_pr_after_moving_its_branch_timed_out(onboarded, fake, config, capsys):
    """The PR shows the new content under the old title until then."""
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    new_commit = git(template, "rev-parse", "--short", "HEAD")
    lost = ("PATCH", f"/git/refs/heads/{SYNC_BRANCH} ")
    fake.time_out_once.add(lost)
    code, out = apply(config("repo"), capsys)
    assert_unknown_outcome(code, out, fake, lost)
    assert not the_pr(fake)["title"].endswith(new_commit)
    commits_before = len(fake.commits)

    code, _ = apply(config("repo"), capsys)

    assert code == 0
    assert the_pr(fake)["title"].endswith(new_commit)
    assert new_commit in the_pr(fake)["body"]
    assert len(fake.commits) == commits_before


def test_a_rerun_finishes_an_undraft_that_timed_out(onboarded, fake, config, capsys):
    template, origin = onboarded
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    edit(origin, CI, "--format=plain .github", "--format=github .github", "edit reverted")
    lost = ("POST", "markPullRequestReadyForReview")
    fake.time_out_once.add(lost)
    code, out = apply(config("repo"), capsys)
    assert_unknown_outcome(code, out, fake, lost)

    code, _ = apply(config("repo"), capsys)

    assert code == 0
    assert not the_pr(fake)["draft"]
    assert "### Conflicts" not in the_pr(fake)["body"]


@pytest.mark.parametrize("pr_exists", [False, True])
def test_turning_auto_merge_on_that_times_out_fails_with_the_pr_url(
    onboarded, fake, config, capsys, pr_exists
):
    template, _ = onboarded
    if pr_exists:
        fake.refuse_graphql.add("enablePullRequestAutoMerge")
        edit_template(template, CACHE_PIN, CACHE_PIN_B)
        apply(config("repo"), capsys)
        fake.refuse_graphql.clear()
        edit_template(template, CACHE_PIN_B, CACHE_PIN_C)
    else:
        edit_template(template, CACHE_PIN, CACHE_PIN_C)
    new_commit = git(template, "rev-parse", "--short", "HEAD")
    lost = ("POST", "enablePullRequestAutoMerge")
    fake.time_out_once.add(lost)

    code, out = apply(config("repo"), capsys)

    assert_unknown_outcome(code, out, fake, lost)
    assert the_pr(fake)["html_url"] in out
    assert the_pr(fake)["title"].endswith(new_commit)  # the last step: the rest is done
    code, out = apply(config("repo"), capsys)
    assert code == 0
    assert "auto-merge on)" in out


def test_a_timed_out_scratch_cleanup_is_a_note_not_a_failure(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    fake.time_out_once.add(("DELETE", SCRATCH_BRANCH))

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert "apply: opened PR" in out
    assert f"deleting the scratch branch {SCRATCH_BRANCH} timed out" in out


@pytest.fixture
def auto_merge_left_on(onboarded, healthy, fake, config, capsys):
    """`repo` has an open pin-only PR with auto-merge on, and the template has since
    changed beyond pins, so it must go off before the new content lands on the PR."""
    template, _ = onboarded
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    apply(config("repo"), capsys)
    assert the_pr(fake)["auto_merge"] is not None
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)


@pytest.mark.parametrize("failure", ["refused", "timed-out"])
def test_the_branch_does_not_move_unless_auto_merge_was_turned_off(
    auto_merge_left_on, fake, config, capsys, failure
):
    if failure == "refused":
        fake.refuse_graphql.add("disablePullRequestAutoMerge")
    else:
        fake.time_out_once.add(("POST", "disablePullRequestAutoMerge"))
    pr_before = {key: the_pr(fake)[key] for key in ("title", "body")}
    head_before = fake.refs[("repo", SYNC_BRANCH)]
    writes_before = len(fake.writes)

    code, out = apply(config("repo", "healthy"), capsys)

    assert code == 1
    assert "apply: failed: GitHubError: couldn't turn auto-merge off on " in out
    assert the_pr(fake)["html_url"] in out
    assert "the branch was not moved" in out
    assert fake.refs[("repo", SYNC_BRANCH)] == head_before
    assert {key: the_pr(fake)[key] for key in pr_before} == pr_before
    to_repo = [c for c in fake.writes[writes_before:] if "org/healthy" not in f"{c[1]} {c[2]}"]
    assert len(to_repo) == 1  # the attempt itself: no commit, no scratch branch
    assert len(fake.pulls["healthy"]) == 1


def test_a_rerun_finishes_after_turning_auto_merge_off_timed_out(
    auto_merge_left_on, fake, config, capsys
):
    fake.time_out_once.add(("POST", "disablePullRequestAutoMerge"))
    title_before = the_pr(fake)["title"]
    head_before = fake.refs[("repo", SYNC_BRANCH)]
    assert apply(config("repo"), capsys)[0] == 1

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert "apply: updated PR" in out
    assert the_pr(fake)["auto_merge"] is None
    assert the_pr(fake)["title"] != title_before
    assert fake.refs[("repo", SYNC_BRANCH)] != head_before


def test_auto_merge_is_turned_off_even_when_the_branch_is_current(onboarded, fake, config, capsys):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    apply(config("repo"), capsys)
    the_pr(fake)["auto_merge"] = {"merge_method": "squash"}

    code, out = apply(config("repo"), capsys)

    assert code == 0
    assert the_pr(fake)["auto_merge"] is None
    assert "already up to date" in out
    assert "auto-merge off (no longer pin-only)" in out


@pytest.fixture
def stuck_gh(monkeypatch):
    monkeypatch.setattr(timed_run, "run", time_out)
    monkeypatch.setattr(sync_pr, "github", REAL_GITHUB)
    monkeypatch.setattr(sync_pr, "token_scopes", REAL_TOKEN_SCOPES)


def test_a_stuck_gh_api_call_is_a_timeout_without_a_status(stuck_gh):
    with pytest.raises(GitHubTimeout, match="PATCH repos/o/r timed out.*outcome is unknown") as e:
        sync_pr.github("PATCH", "repos/o/r", {})
    assert e.value.status is None  # never a 404 or a 422


def test_apply_stops_when_the_scope_check_times_out(stuck_gh, config, capsys):
    assert sync.main(["--apply", "--config", config("repo")]) == 1
    err = capsys.readouterr().err
    assert "couldn't read gh's token scopes: `gh api -i user` timed out" in err
    assert "Stopping before any write" in err
