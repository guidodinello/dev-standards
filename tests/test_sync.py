"""sync.py: the dry-run `copier update` over every registered repo.

Scratch git repos only, no network. The one seam is sync.clone_command: a real run
clones with `gh repo clone`, these tests clone a local file:// "origin" with the
same shallow, blobless, no-checkout flags, so the probe, the checkout and
`copier update` on a depth-1 clone all run for real.
"""

import json
import re
import shutil
from pathlib import Path

import pytest
import yaml
from conftest import (
    CACHE_PIN,
    CACHE_PIN_B,
    CACHE_PIN_C,
    CI,
    REPO_ROOT,
    ZIZMOR,
    ZIZMOR_NEXT,
    commit_all,
    copy_template,
    edit,
    edit_template,
    fail_with,
    git,
    import_module_from_path,
    time_out,
)
from copier import run_copy

import sync
from sync import Status


def run(tmp_path, name="repo"):
    return sync.sync_repo("org", name, tmp_path / "work")


def test_unchanged_when_the_template_did_not_move(onboarded, tmp_path):
    assert run(tmp_path).status is Status.UNCHANGED


def test_clean_update_shows_the_template_change(onboarded, tmp_path):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    result = run(tmp_path)
    assert result.status is Status.CLEAN
    assert f"+        run: uvx {ZIZMOR_NEXT}" in result.diff
    assert not result.answers_only


def test_answers_only_when_no_rendered_file_changes(onboarded, tmp_path):
    """A template commit that renders the same files (here a copier.yml comment)
    still moves `_commit`; PR 4 must tell that apart to skip no-op PRs."""
    template, _ = onboarded
    edit(template, "copier.yml", "# Copier template", "# The Copier template", "comment")
    result = run(tmp_path)
    assert result.status is Status.CLEAN
    assert result.answers_only


def test_pin_conflict_resolves_to_the_template_when_it_is_newer(onboarded, tmp_path):
    template, origin = onboarded
    edit(origin, CI, CACHE_PIN, CACHE_PIN_B, "dependabot bump")  # v99.0.0
    edit_template(template, CACHE_PIN, CACHE_PIN_C)  # v99.1.0
    result = run(tmp_path)
    assert result.status is Status.CLEAN
    assert result.pins_resolved == 1
    assert f"+      - uses: {CACHE_PIN_C}" in result.diff
    assert "<<<<<<<" not in result.diff


def test_pin_conflict_keeps_the_repo_pin_when_it_is_newer(onboarded, tmp_path):
    template, origin = onboarded
    edit(origin, CI, CACHE_PIN, CACHE_PIN_C, "dependabot bump")  # v99.1.0
    edit_template(template, CACHE_PIN, CACHE_PIN_B)  # v99.0.0
    result = run(tmp_path)
    assert result.pins_resolved == 1
    assert result.status is Status.CLEAN
    assert result.answers_only  # ci.yml stays exactly as the repo has it


def test_a_real_conflict_is_left_in_place_and_reported(onboarded, tmp_path):
    template, origin = onboarded
    # zizmor's `uvx` version isn't a Dependabot pin, and the repo edited the same line.
    edit(origin, CI, "--format=github .github", "--format=plain .github", "local edit")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    result = run(tmp_path)
    assert result.status is Status.CONFLICTS
    assert result.conflicted_files == (str(CI),)
    assert result.pins_resolved == 0
    assert "+<<<<<<< before updating" in result.diff
    assert "+>>>>>>> after updating" in result.diff


def test_a_repo_without_an_answers_file_is_not_onboarded(origins, tmp_path):
    origin = tmp_path / "plain"
    origin.mkdir()
    git(origin, "init", "-q")
    (origin / "README.md").write_text("not rendered from the template\n")
    commit_all(origin, "init")
    origins["plain"] = origin
    assert run(tmp_path, "plain").status is Status.NOT_ONBOARDED


def test_updates_to_head_even_when_the_template_has_a_version_tag(onboarded, tmp_path):
    """Decision 3: sync to main HEAD. Without vcs_ref="HEAD" Copier would pick the
    latest PEP 440 tag, here the commit the repo is already on."""
    template, _ = onboarded
    git(template, "tag", "1.0.0")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    assert ZIZMOR_NEXT in run(tmp_path).diff


# ── CHANGELOG.md: rendered on the first copy only ─────────────────────────────

CHANGELOG = "CHANGELOG.md"


def change_template_and_its_changelog(template):
    with (template / "templates" / "copier" / CHANGELOG).open("a") as f:
        f.write("\n- A template-only line\n")
    commit_all(template, "template changelog change")
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)


def without_the_changelog_exclude(copier_yml: str) -> str:
    """copier.yml as before the fix: the `_exclude` entry naming CHANGELOG.md (read
    from the parsed list, not spelled out here) dropped, every other key kept."""
    excludes = yaml.safe_load(copier_yml)["_exclude"]
    (entry,) = (pattern for pattern in excludes if CHANGELOG in pattern)
    old = "".join(line for line in copier_yml.splitlines(True) if entry not in line)
    assert yaml.safe_load(old)["_exclude"] == [p for p in excludes if p != entry]
    return old


def assert_changelog_untouched(result):
    assert result.status is Status.CLEAN
    assert f"+        run: uvx {ZIZMOR_NEXT}" in result.diff  # the template change came in
    assert CHANGELOG not in [path for path, _ in result.changes]
    assert CHANGELOG not in result.diff


def test_a_sync_never_adds_a_changelog_the_repo_does_not_have(onboarded, tmp_path):
    """_skip_if_exists alone re-renders a missing CHANGELOG.md on every update; the
    update-time _exclude keeps the template's placeholder out."""
    template, origin = onboarded
    (origin / CHANGELOG).unlink()
    commit_all(origin, "no changelog")
    change_template_and_its_changelog(template)
    assert_changelog_untouched(run(tmp_path))


def test_no_changelog_is_added_when_the_repo_is_on_a_commit_before_the_exclude(tmp_path, origins):
    """The repo's `_commit` predates the update-time _exclude. Copier renders that
    old commit with the new template's excludes, so CHANGELOG.md is in neither
    render and isn't added (nor seen as deleted)."""
    (tmp_path / "template").mkdir()
    template = copy_template(tmp_path / "template")
    current = (template / "copier.yml").read_text()
    (template / "copier.yml").write_text(without_the_changelog_exclude(current))
    git(template, "init", "-q")
    commit_all(template, "before the exclude")
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q")
    git(origin, "config", "uploadpack.allowFilter", "true")
    run_copy(str(template), origin, defaults=True, quiet=True)
    (origin / CHANGELOG).unlink()
    commit_all(origin, "render, no changelog")
    origins["repo"] = origin
    (template / "copier.yml").write_text(current)
    commit_all(template, "the exclude")
    change_template_and_its_changelog(template)
    assert_changelog_untouched(run(tmp_path))


def test_a_sync_leaves_the_repos_own_changelog_alone(onboarded, tmp_path):
    template, origin = onboarded
    own = "# Changelog\n\nThe repo's own history.\n"
    (origin / CHANGELOG).write_text(own)
    commit_all(origin, "own changelog")
    change_template_and_its_changelog(template)
    result = run(tmp_path)
    assert_changelog_untouched(result)
    assert (tmp_path / "work" / "repo" / CHANGELOG).read_text() == own


def test_main_reports_every_repo_and_never_pushes(onboarded, origins, tmp_path, capsys):
    template, origin = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    origins["gone"] = tmp_path / "does-not-exist"
    config = tmp_path / "github-standard.json"
    config.write_text(
        json.dumps({"org": "org", "repos": {"repo": {}, "gone": {}, "_comment": "ignored"}})
    )
    config_before = config.read_text()
    refs_before = git(origin, "show-ref")

    assert sync.main(["--config", str(config)]) == 1  # "gone" errored
    out = capsys.readouterr().out

    assert "DRY RUN" in out
    assert "[clean] repo" in out
    assert "[error] gone" in out
    assert "2 repos: 0 skipped, 0 not onboarded, 0 unchanged, 1 clean, 0 conflicts, 1 error" in out
    assert git(origin, "show-ref") == refs_before  # nothing pushed
    assert config.read_text() == config_before  # config only read


def test_main_syncs_when_the_temp_dir_is_behind_a_symlink(
    onboarded, symlinked_tmp, tmp_path, capsys
):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    config = tmp_path / "github-standard.json"
    config.write_text(json.dumps({"org": "org", "repos": {"repo": {}}}))

    code = sync.main(["--config", str(config)])

    assert "[clean] repo" in capsys.readouterr().out
    assert code == 0


def _break_answers(origin, key, value):
    path = origin / ".copier-answers.yml"
    text = path.read_text()
    line = next(line for line in text.splitlines() if line.startswith(f"{key}:"))
    path.write_text(text.replace(line, f"{key}: {value}"))
    commit_all(origin, f"break {key}")


@pytest.mark.parametrize(
    ("key", "value"),
    [
        pytest.param("_commit", "deadbee", id="unknown-commit"),  # ValueError in Copier
        pytest.param(  # plumbum ProcessExecutionError: git clone of the URL fails
            "_src_path", "file:///nonexistent/template.git", id="unreachable-template-url"
        ),
    ],
)
def test_a_failing_update_is_that_repos_error_and_the_run_continues(
    onboarded, origins, tmp_path, capsys, key, value
):
    """The docstring promises the other repos still run: an exception from one
    repo's update (not only CopierError / CalledProcessError) is reported as that
    repo's error, and main() still syncs the next repo and prints the summary."""
    template, origin = onboarded
    _break_answers(origin, key, value)
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)
    (tmp_path / "healthy").mkdir()
    git(tmp_path / "healthy", "clone", "-q", str(origin), ".")
    git(tmp_path / "healthy", "revert", "--no-edit", "HEAD")  # answers file restored
    origins["healthy"] = tmp_path / "healthy"
    config = tmp_path / "github-standard.json"
    config.write_text(json.dumps({"org": "org", "repos": {"repo": {}, "healthy": {}}}))

    assert sync.main(["--config", str(config)]) == 1
    out = capsys.readouterr().out
    assert "[error] repo: " in out
    assert "[clean] healthy" in out
    assert "2 repos: 0 skipped, 0 not onboarded, 0 unchanged, 1 clean, 0 conflicts, 1 error" in out


def test_ctrl_c_is_not_swallowed(onboarded, tmp_path, monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(sync, "run_update", interrupted)
    with pytest.raises(KeyboardInterrupt):
        run(tmp_path)


def test_main_rejects_an_unregistered_repo(tmp_path):
    config = tmp_path / "github-standard.json"
    config.write_text(json.dumps({"org": "org", "repos": {"repo": {}}}))
    assert sync.main(["other", "--config", str(config)]) == 1


def test_the_default_config_is_the_one_next_to_the_script(tmp_path, capsys):
    """A copy of sync.py in another directory reads the config beside it. Asking for
    an unregistered repo makes main() name the config it read and stop before any
    clone."""
    script = shutil.copy(REPO_ROOT / "sync.py", tmp_path / "sync.py")
    config = tmp_path / "github-standard.json"
    config.write_text(json.dumps({"org": "org", "repos": {"repo": {}}}))

    code = import_module_from_path("sync_copy", script).main(["not-registered"])

    assert capsys.readouterr().err == f"not-registered is not registered in {config}\n"
    assert code == 1


CACHE_COMMENT = (
    "        # Persistent homelab runners keep ~/.cache/pre-commit on disk; restoring or\n"
)


def test_a_pin_only_template_change_keeps_the_repo_file_around_it(onboarded, tmp_path):
    """The repo edited the line next to a pin the template bumped: Copier's merge
    conflicts on the hunk, but the template changed nothing but that pin."""
    template, origin = onboarded
    edit(origin, CI, CACHE_COMMENT, "        # our own comment\n", "local edit")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    result = run(tmp_path)
    assert result.status is Status.CLEAN
    old, new = CACHE_PIN.split("@")[1], CACHE_PIN_C.split("@")[1]
    assert result.resolved_pins == (sync.ResolvedPin(str(CI), "actions/cache", old, new, new),)
    assert f"-      - uses: {CACHE_PIN}" in result.diff
    assert f"+      - uses: {CACHE_PIN_C}" in result.diff
    assert "-        # our own comment" not in result.diff  # the repo's edit stays
    assert "<<<<<<<" not in result.diff


def test_a_template_change_beyond_pins_keeps_copiers_conflict(onboarded, tmp_path):
    template, origin = onboarded
    edit(origin, CI, CACHE_COMMENT, "        # our own comment\n", "local edit")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    edit_template(template, CACHE_COMMENT, "        # the template's comment\n")
    result = run(tmp_path)
    assert result.status is Status.CONFLICTS
    assert result.conflicted_files == (str(CI),)


def test_a_copier_yml_change_keeps_copiers_conflict(onboarded, tmp_path):
    """copier.yml's questions and settings can change what renders: fail closed."""
    template, origin = onboarded
    edit(origin, CI, CACHE_COMMENT, "        # our own comment\n", "local edit")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    edit(template, "copier.yml", "# Copier template", "# The Copier template", "comment")
    result = run(tmp_path)
    assert result.status is Status.CONFLICTS


def test_a_pin_bump_alone_is_pin_only(onboarded, tmp_path):
    template, _ = onboarded
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    result = run(tmp_path)
    assert result.status is Status.CLEAN
    assert result.pin_only
    assert "pin bumps only" in sync.describe(result)


def test_any_other_change_is_not_pin_only(onboarded, tmp_path):
    template, _ = onboarded
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)  # a `uvx` version, not a pin
    result = run(tmp_path)
    assert result.status is Status.CLEAN
    assert not result.pin_only


def test_a_file_the_template_adds_is_not_pin_only(onboarded, tmp_path):
    template, _ = onboarded
    (template / "templates/copier/NEW.md").write_text("new\n")
    commit_all(template, "add a file")
    assert not run(tmp_path).pin_only


def test_template_files_the_repo_lacks_are_reported_but_not_its_own(onboarded, tmp_path):
    """Copier's update reads a missing template file as deleted on purpose and never
    adds it back; CHANGELOG.md is the repo's own after the first render."""
    _, origin = onboarded
    git(origin, "rm", "-q", ".github/dependabot.yml", "CHANGELOG.md")
    commit_all(origin, "drop files")
    result = run(tmp_path)
    assert result.status is Status.UNCHANGED
    assert result.missing_files == (".github/dependabot.yml",)
    assert "template files missing" in sync.describe(result)


def test_a_repo_with_every_template_file_reports_none_missing(onboarded, tmp_path):
    assert run(tmp_path).missing_files == ()


# ── bump_template_pins ──────────────────────────────────────────────────────

CHECKOUT_7 = "actions/checkout@" + "a" * 40 + " # v7"
CHECKOUT_8 = "actions/checkout@" + "e" * 40 + " # v8"


def uses(*pins: str) -> str:
    return "".join(f"      - uses: {pin}\n" for pin in pins)


def test_bumps_every_occurrence_the_repo_has_wherever_it_moved_it():
    repo = "jobs:\n  mine:\n" + uses(CACHE_PIN_B) + "  extra:\n" + uses(CACHE_PIN_B)
    merged, pins = sync.bump_template_pins(repo, uses(CACHE_PIN_B), uses(CACHE_PIN_C))
    assert merged == repo.replace(CACHE_PIN_B, CACHE_PIN_C)
    old, new = CACHE_PIN_B.split("@")[1], CACHE_PIN_C.split("@")[1]
    assert pins == [
        ("actions/cache", old, new, new),
    ]


def test_keeps_a_repo_pin_newer_than_the_template():
    repo = uses(CACHE_PIN_C)
    merged, _ = sync.bump_template_pins(repo, uses(CACHE_PIN), uses(CACHE_PIN_B))
    assert merged == repo


def test_moves_only_the_names_the_template_bumped():
    """The repo's other pins differ from the template's too; they're not this sync's."""
    repo = uses(CHECKOUT_8, CACHE_PIN_B)
    merged, _ = sync.bump_template_pins(
        repo, uses(CHECKOUT_7, CACHE_PIN_B), uses(CHECKOUT_7, CACHE_PIN_C)
    )
    assert merged == uses(CHECKOUT_8, CACHE_PIN_C)


def test_a_name_the_repo_no_longer_pins_is_skipped():
    merged, pins = sync.bump_template_pins(uses(CHECKOUT_7), uses(CACHE_PIN_B), uses(CACHE_PIN_C))
    assert (merged, pins) == (uses(CHECKOUT_7), [])


@pytest.mark.parametrize(
    ("repo", "old", "new"),
    [
        pytest.param(
            uses(CACHE_PIN_B), uses(CACHE_PIN_B), uses(CACHE_PIN_C) + "# new\n", id="non-pin-change"
        ),
        pytest.param(
            uses(CACHE_PIN_B, CACHE_PIN),
            uses(CACHE_PIN_B),
            uses(CACHE_PIN_C),
            id="repo-two-versions",
        ),
        pytest.param(
            uses(CACHE_PIN_B),
            uses(CACHE_PIN_B, CACHE_PIN_B),
            uses(CACHE_PIN_C, CACHE_PIN_B),
            id="template-two-versions",
        ),
        pytest.param(
            uses("actions/cache@main"),
            uses(CACHE_PIN_B),
            uses(CACHE_PIN_C),
            id="unparseable-version",
        ),
    ],
)
def test_fails_closed(repo, old, new):
    assert sync.bump_template_pins(repo, old, new) is None


# ── the `ruff` to `ruff-check` hook rename ──────────────────────────────────

HOOKS = Path(".pre-commit-config.yaml")
FORMAT_HOOK = "      - id: ruff-format\n"
ARGS = "        args: [--fix, --exit-non-zero-on-fix]\n"
OLD_HOOK = "      - id: ruff\n" + ARGS
NEW_HOOK = "      - id: ruff-check\n" + ARGS
RUFF = "  - repo: https://github.com/astral-sh/ruff-pre-commit\n"
LOCAL = "  - repo: local\n"
# A project's own hook that happens to be called `ruff`: never the template's to rename.
LOCAL_HOOK = (
    "  - repo: local\n"
    "    hooks:\n"
    "      - id: ruff\n"
    "        name: ruff\n"
    "        entry: ruff check\n"
    "        language: system\n"
)


def hook_ids(text: str) -> list[str]:
    return sorted(line.split()[-1] for line in text.splitlines() if "- id: ruff" in line)


def indented_further(text: str) -> str:
    """The layout of a project that indents its whole file differently."""
    widths = {2: 4, 4: 6, 6: 10, 8: 12}
    new = re.sub(r"^ +", lambda m: " " * widths.get(len(m[0]), len(m[0])), text, flags=re.MULTILINE)
    assert yaml.safe_load(new) == yaml.safe_load(text)
    return new


@pytest.fixture
def before_the_rename(tmp_path, origins):
    """(template, origin): a repo rendered while the template still said `ruff`, and
    the template then committed with `ruff-check`."""
    (tmp_path / "template").mkdir()
    template = copy_template(tmp_path / "template")
    source = template / "templates" / "copier" / f"{HOOKS}.jinja"
    renamed = source.read_text()
    assert FORMAT_HOOK + NEW_HOOK in renamed
    source.write_text(renamed.replace(NEW_HOOK, OLD_HOOK))
    git(template, "init", "-q")
    commit_all(template, "before the rename")
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q")
    git(origin, "config", "uploadpack.allowFilter", "true")
    run_copy(str(template), origin, defaults=True, quiet=True)
    commit_all(origin, "render")
    origins["repo"] = origin
    source.write_text(renamed)
    commit_all(template, "rename the hook")
    return template, origin


@pytest.mark.parametrize(
    "by_hand",
    [
        pytest.param(lambda t: t.replace(OLD_HOOK, NEW_HOOK), id="renamed"),
        pytest.param(
            lambda t: t.replace(FORMAT_HOOK + OLD_HOOK, NEW_HOOK + FORMAT_HOOK),
            id="renamed-and-reordered",
        ),
        pytest.param(
            lambda t: indented_further(t.replace(OLD_HOOK, NEW_HOOK)),
            id="renamed-and-reindented",
        ),
    ],
)
def test_a_repo_that_renamed_the_hook_itself_keeps_its_file(before_the_rename, tmp_path, by_hand):
    _, origin = before_the_rename
    path = origin / HOOKS
    own = by_hand(path.read_text())
    assert own != path.read_text()
    path.write_text(own)
    commit_all(origin, "rename the hook by hand")

    result = run(tmp_path)

    assert result.status is Status.CLEAN
    assert result.answers_only
    assert (tmp_path / "work" / "repo" / HOOKS).read_text() == own


def test_a_repo_still_on_the_old_id_is_renamed_in_its_own_order(before_the_rename, tmp_path):
    _, origin = before_the_rename
    edit(origin, HOOKS, FORMAT_HOOK + OLD_HOOK, OLD_HOOK + FORMAT_HOOK, "reorder")

    result = run(tmp_path)

    assert result.status is Status.CLEAN
    assert not result.pin_only  # a renamed hook is reviewed, not auto-merged
    text = (tmp_path / "work" / "repo" / HOOKS).read_text()
    assert NEW_HOOK + FORMAT_HOOK in text
    assert hook_ids(text) == ["ruff-check", "ruff-format"]


def test_the_rename_with_another_template_change_keeps_copiers_conflict(
    before_the_rename, tmp_path
):
    template, origin = before_the_rename
    edit(origin, HOOKS, FORMAT_HOOK + OLD_HOOK, NEW_HOOK + FORMAT_HOOK, "rename and reorder")
    source = Path("templates/copier") / f"{HOOKS}.jinja"
    edit(template, source, ARGS, "        args: [--fix]\n", "change the args too")

    result = run(tmp_path)

    assert result.status is Status.CONFLICTS
    assert result.conflicted_files == (str(HOOKS),)


def test_a_repos_own_ruff_hook_is_not_renamed(before_the_rename, tmp_path):
    _, origin = before_the_rename
    path = origin / HOOKS
    text = path.read_text()
    assert FORMAT_HOOK + OLD_HOOK in text
    own = text.replace(FORMAT_HOOK + OLD_HOOK, OLD_HOOK + FORMAT_HOOK) + "\n" + LOCAL_HOOK
    path.write_text(own)
    commit_all(origin, "reorder, and a local ruff hook")

    result = run(tmp_path)

    assert result.status is Status.CLEAN
    assert (tmp_path / "work" / "repo" / HOOKS).read_text() == own.replace(
        OLD_HOOK + FORMAT_HOOK, NEW_HOOK + FORMAT_HOOK
    )


def test_a_repo_with_only_its_own_ruff_hook_keeps_copiers_merge(before_the_rename, tmp_path):
    _, origin = before_the_rename
    path = origin / HOOKS
    text = path.read_text()
    official = text[text.index(RUFF) :]
    path.write_text(text.replace(official, LOCAL_HOOK))
    commit_all(origin, "a local ruff hook instead of the official one")

    result = run(tmp_path)

    assert result.status is Status.CONFLICTS
    merged = (tmp_path / "work" / "repo" / HOOKS).read_text()
    ours = merged.split(sync.CONFLICT_START)[1].split(sync.CONFLICT_MID)[0]
    assert LOCAL_HOOK.removeprefix(LOCAL + "    hooks:\n") in ours  # untouched


def hooks(*ids: str) -> str:
    return "".join(f"      - id: {hook}\n" for hook in ids)


def entry(repo_line: str, *ids: str) -> str:
    return repo_line + "    hooks:\n" + hooks(*ids)


def pre_commit_config(*entries: str) -> str:
    return "repos:\n" + "".join(entries)


def bump_over_the_rename(repo: str):
    old = pre_commit_config(entry(RUFF, "ruff-format", "ruff"))
    new = pre_commit_config(entry(RUFF, "ruff-format", "ruff-check"))
    return sync.bump_template_pins(repo, old, new)


@pytest.mark.parametrize(
    "repo",
    [
        pytest.param(pre_commit_config(entry(RUFF, "ruff-check", "ruff")), id="has-both-ids"),
        pytest.param(pre_commit_config(entry(RUFF, "ruff-format")), id="has-neither"),
        pytest.param(pre_commit_config(entry(LOCAL, "ruff")), id="only-a-local-ruff"),
        pytest.param(pre_commit_config(entry(LOCAL, "ruff-check")), id="only-a-local-ruff-check"),
        pytest.param(hooks("ruff"), id="no-entry-to-tell-by"),
        pytest.param("repos: [\n", id="not-yaml"),
    ],
)
def test_a_rename_with_no_single_official_hook_keeps_copiers_merge(repo):
    assert bump_over_the_rename(repo) is None


@pytest.mark.parametrize("local_id", ["ruff", "ruff-check"])
def test_the_rename_stays_inside_the_official_entry(local_id):
    local = entry(LOCAL, local_id)
    merged, _ = bump_over_the_rename(pre_commit_config(local, entry(RUFF, "ruff"), local))
    assert merged == pre_commit_config(local, entry(RUFF, "ruff-check"), local)


@pytest.mark.parametrize(
    ("written", "renamed"),
    [
        pytest.param("    hooks: [{id: ruff}]\n", "    hooks: [{id: ruff-check}]\n", id="flow"),
        pytest.param(
            "    hooks:\n      - id: 'ruff'  # lint\n",
            "    hooks:\n      - id: 'ruff-check'  # lint\n",
            id="quoted-with-a-comment",
        ),
    ],
)
def test_the_rename_finds_the_hook_however_it_is_written(written, renamed):
    merged, _ = bump_over_the_rename(pre_commit_config(RUFF + written))
    assert merged == pre_commit_config(RUFF + renamed)


def test_the_rename_finds_an_entry_whose_repo_key_is_not_first():
    def config(hook: str) -> str:
        return pre_commit_config(
            entry(LOCAL, "ruff"),
            f"  - hooks:\n      - id: {hook}\n    repo: {RUFF.split()[-1]}\n",
        )

    merged, _ = bump_over_the_rename(config("ruff"))
    assert merged == config("ruff-check")


def test_the_rename_and_a_rev_bump_in_the_same_range_both_apply():
    def config(rev: str, hook: str) -> str:
        return pre_commit_config(RUFF + f"    rev: {rev}\n    hooks:\n" + hooks(hook))

    merged, pins = sync.bump_template_pins(
        config("v0.17.8", "ruff-check"), config("v0.17.8", "ruff"), config("v0.18.0", "ruff-check")
    )
    assert merged == config("v0.18.0", "ruff-check")
    assert [pin[3] for pin in pins] == ["v0.18.0"]


# ── resolve_pin_conflicts ───────────────────────────────────────────────────


def hunk(ours: str, theirs: str) -> str:
    return f"<<<<<<< before updating\n{ours}=======\n{theirs}>>>>>>> after updating\n"


def test_pre_commit_rev_resolves_with_the_repo_line_above_the_hunk():
    text = RUFF + hunk("    rev: v0.18.0\n", "    rev: v0.17.9\n") + "    hooks:\n"
    resolved, pins, left = sync.resolve_pin_conflicts(text)
    assert resolved == RUFF + "    rev: v0.18.0\n    hooks:\n"
    assert pins == [
        ("https://github.com/astral-sh/ruff-pre-commit", "v0.18.0", "v0.17.9", "v0.18.0")
    ]
    assert left == 0


def test_each_hunk_resolves_on_its_own():
    other = "  - repo: https://github.com/asottile/pyupgrade\n"
    text = (
        RUFF
        + hunk("    rev: v0.17.0\n", "    rev: v0.18.0\n")
        + other
        + hunk("    rev: v3.22.0\n", "    rev: v3.21.0\n")
    )
    resolved, pins, left = sync.resolve_pin_conflicts(text)
    assert resolved == RUFF + "    rev: v0.18.0\n" + other + "    rev: v3.22.0\n"
    assert (len(pins), left) == (2, 0)


@pytest.mark.parametrize(
    ("ours", "theirs"),
    [
        pytest.param(  # a pin plus another change
            f"      - uses: {CACHE_PIN_B}\n        with: {{x: 1}}\n",
            f"      - uses: {CACHE_PIN_C}\n        with: {{x: 2}}\n",
            id="mixed",
        ),
        pytest.param(
            "      - uses: actions/cache@main\n",
            f"      - uses: {CACHE_PIN_C}\n",
            id="unparseable-version",
        ),
        pytest.param(  # same tag, different commit: suspicious, a human decides
            "      - uses: actions/cache@" + "d" * 40 + " # v99.1.0\n",
            f"      - uses: {CACHE_PIN_C}\n",
            id="equal-versions-different-shas",
        ),
        pytest.param(
            "      - uses: actions/cache@" + "d" * 40 + "\n",
            f"      - uses: {CACHE_PIN_C}\n",
            id="sha-without-tag",
        ),
    ],
)
def test_hunks_that_are_not_comparable_pin_bumps_stay_conflicts(ours, theirs):
    text = "    steps:\n" + hunk(ours, theirs)
    assert sync.resolve_pin_conflicts(text) == (text, [], 1)


# ── file modes createCommitOnBranch can't carry ─────────────────────────────


def test_staged_changes_flag_executables_symlinks_and_mode_changes(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    for name in ("plain", "was-plain", "deleted-script"):
        (repo / name).write_text(f"{name}\n")
    (repo / "deleted-script").chmod(0o755)
    commit_all(repo, "init")
    (repo / "plain").write_text("changed\n")  # regular file: fine
    (repo / "was-plain").chmod(0o755)  # mode change
    (repo / "new-script").write_text("#!/bin/sh\n")
    (repo / "new-script").chmod(0o755)  # new executable
    (repo / "link").symlink_to("plain")  # new symlink
    (repo / "deleted-script").unlink()  # deleting needs no mode: fine
    git(repo, "add", "-A")

    changes, unsupported = sync._staged_changes(repo)

    assert dict(changes) == {"plain": b"changed\n", "deleted-script": None}
    assert sorted(unsupported) == ["link", "new-script", "was-plain"]


# ── the config's skip list ──────────────────────────────────────────────────


def test_a_skipped_repo_is_reported_with_its_reason_and_never_cloned(
    onboarded, origins, tmp_path, capsys, monkeypatch
):
    cloned = []
    real_clone = sync.clone_command
    monkeypatch.setattr(
        sync,
        "clone_command",
        lambda org, repo, dest: cloned.append(repo) or real_clone(org, repo, dest),
    )
    origins["kept-out"] = tmp_path / "does-not-exist"  # a clone would be an error
    config = tmp_path / "github-standard.json"
    config.write_text(
        json.dumps(
            {
                "org": "org",
                "repos": {
                    "repo": {},
                    "kept-out": {"template_sync": {"skip": "diverged on purpose"}},
                },
            }
        )
    )

    assert sync.main(["--config", str(config)]) == 0
    out = capsys.readouterr().out
    assert "[skipped] kept-out: diverged on purpose" in out
    assert "2 repos: 1 skipped, 0 not onboarded, 1 unchanged, 0 clean, 0 conflicts, 0 error" in out
    assert cloned == ["repo"]


@pytest.mark.parametrize(
    "entry",
    [
        pytest.param({"template_sync": {"skip": ""}}, id="empty-reason"),
        pytest.param({"template_sync": {"skip": True}}, id="not-a-reason"),
        pytest.param({"template_sync": "skip"}, id="not-an-object"),
        pytest.param({"template_sync": {}}, id="no-skip-key"),
        pytest.param({"template_sync": {"skpi": "diverged"}}, id="misspelled-key"),
        pytest.param({"template_sync": {"skip": "x", "extra": 1}}, id="extra-key"),
    ],
)
def test_a_malformed_skip_entry_is_an_error_and_the_repo_is_not_touched(
    onboarded, tmp_path, capsys, monkeypatch, entry
):
    """Fails closed: a skip someone meant to write, but wrote wrong, must not sync."""
    monkeypatch.setattr(sync, "clone_command", lambda *a: pytest.fail("cloned"))
    config = tmp_path / "github-standard.json"
    config.write_text(json.dumps({"org": "org", "repos": {"repo": entry}}))
    assert sync.main(["--config", str(config)]) == 1
    assert "[error] repo: github-standard.json: template_sync" in capsys.readouterr().out


# ── a stuck or refused git command is that repo's error, never an answer ──────

TEMPLATE_CLONE = "git clone -q --no-checkout"


@pytest.fixture
def dry_run(tmp_path, capsys):
    """main() over the named repos, as a dry run."""

    def run(*repos):
        config = tmp_path / "github-standard.json"
        config.write_text(json.dumps({"org": "org", "repos": {name: {} for name in repos}}))
        return sync.main(["--config", str(config)]), capsys.readouterr().out

    return run


@pytest.mark.parametrize(
    "command",
    [
        pytest.param("--filter=blob:none", id="repo-clone"),
        pytest.param("git ls-tree", id="answers-file-probe"),  # not "not onboarded"
        pytest.param("git checkout", id="checkout"),
        pytest.param(TEMPLATE_CLONE, id="template-clone"),  # not "no missing files"
        pytest.param("git show HEAD:", id="pin-only-check"),  # not "beyond pins"
    ],
)
def test_a_stuck_command_is_that_repos_error_and_the_next_repo_syncs(
    onboarded, healthy, on_command, dry_run, command
):
    template, _ = onboarded
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    on_command(command, time_out)

    code, out = dry_run("repo", "healthy")

    assert code == 1
    (error,) = (line for line in out.splitlines() if line.startswith("[error] repo: "))
    assert command in error
    assert "timed out after" in error
    assert error.endswith("connecting to host")  # what git had said by then
    assert "[clean] healthy: pin bumps only" in out


def test_a_stuck_template_diff_is_not_read_as_a_changed_copier_yml(onboarded, on_command, dry_run):
    """A conflicted file is resolved from the template's own history. A git command that
    fails there keeps Copier's conflict; one that is stuck says nothing."""
    template, origin = onboarded
    edit(origin, CI, CACHE_PIN, CACHE_PIN_B, "dependabot bump")
    edit_template(template, CACHE_PIN, CACHE_PIN_C)
    on_command("git diff --quiet", time_out)

    code, out = dry_run("repo")

    assert code == 1
    assert "[error] repo: `git diff --quiet" in out


def test_what_a_killed_template_clone_left_behind_is_never_used(
    onboarded, healthy, on_command, dry_run
):
    template, _ = onboarded
    edit_template(template, ZIZMOR, ZIZMOR_NEXT)

    def killed_halfway(cmd, **kwargs):
        partial = Path(cmd[-1])
        partial.mkdir()
        (partial / "half-a-pack").write_text("x")
        time_out(cmd, **kwargs)

    on_command(TEMPLATE_CLONE, killed_halfway)

    code, out = dry_run("repo", "healthy")

    assert code == 1
    assert "[error] repo: " in out
    assert "[clean] healthy" in out


def test_a_failed_answers_file_probe_is_not_read_as_not_onboarded(
    onboarded, healthy, on_command, dry_run
):
    on_command("HEAD", fail_with("fatal: not a tree object\n"))  # the first git call on the clone

    code, out = dry_run("repo", "healthy")

    assert code == 1
    assert "[error] repo: fatal: not a tree object" in out
    assert "[unchanged] healthy" in out


@pytest.mark.parametrize("command", ["--filter=blob:none", "git checkout", TEMPLATE_CLONE])
def test_the_reason_git_or_ssh_gives_reaches_the_error_line(
    onboarded, on_command, dry_run, command
):
    """Clones have no terminal: a prompt becomes a refusal, and this is where it shows."""
    on_command(command, fail_with("Host key verification failed.\n"))

    code, out = dry_run("repo")

    assert code == 1
    (error,) = (line for line in out.splitlines() if line.startswith("[error] repo: "))
    assert error.endswith("Host key verification failed.")
