"""Scenario tests for the upgrade Git/PR guardrails."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SPEC = importlib.util.spec_from_file_location(
    "upgrade_workflow", Path(__file__).parents[1] / "src" / "upgrade_workflow.py"
)
workflow = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(workflow)

BRANCH = "KF-1234-upgrade-my-component-2.15.0-to-2.16.0"


def run(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "charm"
    path.mkdir()
    run(path, "init", "-q", "-b", "main")
    run(path, "config", "user.email", "test@example.com")
    run(path, "config", "user.name", "Test")
    run(path, "remote", "add", "origin", "git@github.com:me/charm.git")
    run(path, "remote", "add", "upstream", "https://github.com/canonical/charm.git")
    (path / "src").mkdir()
    (path / "src" / "charm.py").write_text("old\n")
    (path / "README.md").write_text("readme\n")
    run(path, "add", ".")
    run(path, "commit", "-q", "-m", "base")
    return path


@pytest.fixture
def ready(repo):
    """A state that passes publish-check on a prepared upgrade branch."""
    state = workflow.new_state(
        repo, "KF-1234", "my-component", "2.15.0", "2.16.0", "main", "origin"
    )
    run(repo, "switch", "-q", "-c", BRANCH)
    (repo / "src" / "charm.py").write_text("new\n")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_new.py").write_text("def test(): pass\n")
    state["allowlist"] = ["src/charm.py", "tests/"]
    workflow.authorize(state, ["create-branch", "edit", "commit", "push", "open-draft-pr"])
    print_ = workflow.fingerprint(repo, state["base"]["commit"], state["allowlist"])
    state["validation"].update(
        fingerprint=print_, lint="PASS", unit="PASS", integration_collection="PASS"
    )
    state["review"]["rounds"] = [
        {"round": 1, "fingerprint": print_, "status": "PASS", "findings": []}
    ]
    state["user_confirmed"] = True
    state["summary"] = "Upgrade my-component."
    state["changes"] = [{"area": "Images", "summary": "Use upstream 2.16.0 image."}]
    state["release_notes"] = [{"summary": "No behavior changes.", "url": "https://x"}]
    return state


def test_branch_name_uses_jira_prefix_and_rejects_invented_keys():
    assert workflow.branch_name("KF-1234", "My Component", "2.15.0", "2.16.0") == (
        "KF-1234-upgrade-my-component-2.15.0-to-2.16.0"
    )
    with pytest.raises(ValueError, match="Jira"):
        workflow.branch_name("KF-XXXX", "my-component", "2.15.0", "2.16.0")
    with pytest.raises(ValueError, match="version"):
        workflow.branch_name("KF-1", "my-component", "2.15.0", "2.16 rc")


def test_branch_name_supports_other_jira_projects_and_no_ticket():
    assert workflow.branch_name("ABC-42", "controller", "1", "2") == (
        "ABC-42-upgrade-controller-1-to-2"
    )
    assert workflow.branch_name(None, "controller", "1", "2") == ("feat-upgrade-controller-1-to-2")


@pytest.mark.parametrize(
    ("body", "comments", "expected"),
    [
        ("See https://example.atlassian.net/browse/ABC-123.", [], "ABC-123"),
        ("", [{"body": "Ticket: https://jira.example/browse/KF-9246."}], "KF-9246"),
        ("Mention ABC-123 but no Jira link", [], None),
        ("No ticket", [], None),
    ],
)
def test_issue_jira_key_reads_body_and_comments(monkeypatch, body, comments, expected):
    def fake_run(command, **kwargs):
        assert command == [
            "gh",
            "issue",
            "view",
            "223",
            "--repo",
            "canonical/charm",
            "--json",
            "body,comments",
        ]
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"body": body, "comments": comments}), ""
        )

    monkeypatch.setattr(workflow.subprocess, "run", fake_run)
    assert workflow.issue_jira_key("https://github.com/canonical/charm/issues/223") == expected


def test_issue_jira_key_rejects_ambiguous_or_failed_lookup(monkeypatch):
    def result(body, code=0):
        return subprocess.CompletedProcess(
            [], code, json.dumps({"body": body, "comments": []}), "lookup failed"
        )

    monkeypatch.setattr(
        workflow.subprocess,
        "run",
        lambda *args, **kwargs: result(
            "https://jira.example/browse/ABC-123 https://jira.example/browse/DEF-456"
        ),
    )
    with pytest.raises(ValueError, match="Multiple linked Jira"):
        workflow.issue_jira_key("https://github.com/canonical/charm/issues/223")
    monkeypatch.setattr(workflow.subprocess, "run", lambda *args, **kwargs: result("", 1))
    with pytest.raises(RuntimeError, match="lookup failed"):
        workflow.issue_jira_key("https://github.com/canonical/charm/issues/223")
    with pytest.raises(ValueError, match="GitHub issue URL"):
        workflow.issue_jira_key("https://github.com/canonical/charm/pull/223")


@pytest.mark.parametrize("jira_key", ["ABC-123", None])
def test_issue_input_populates_state_and_branch(repo, tmp_path, monkeypatch, jira_key):
    issue = "https://github.com/canonical/charm/issues/223"
    monkeypatch.setattr(workflow, "issue_jira_key", lambda url: jira_key)
    run_dir = tmp_path / "run"
    assert (
        workflow.main(
            [
                "init-run",
                "--run-dir",
                str(run_dir),
                "--repo",
                str(repo),
                "--issue",
                issue,
                "--component",
                "controller",
                "--old",
                "1",
                "--new",
                "2",
                "--base",
                "main",
            ]
        )
        == 0
    )
    state = json.loads((run_dir / "state.json").read_text())
    assert state["jira_key"] == jira_key
    assert state["issue_url"] == issue
    assert state["branch"] == f"{jira_key or 'feat'}-upgrade-controller-1-to-2"
    state["summary"] = "Upgrade controller."
    state["changes"] = [{"summary": "Update image."}]
    body = workflow.pr_body(state)
    refs = body.splitlines()[2]
    assert refs == ("Closes #223 · ABC-123" if jira_key else "Closes #223")
    assert "None" not in state["pr"]["title"]


def test_branch_name_cli_without_identifier(capsys):
    assert (
        workflow.main(["branch-name", "--component", "controller", "--old", "1", "--new", "2"])
        == 0
    )
    assert capsys.readouterr().out.strip() == "feat-upgrade-controller-1-to-2"


def test_fallback_branch_passes_publish_check(repo, ready):
    branch = "feat-upgrade-my-component-2.15.0-to-2.16.0"
    run(repo, "switch", "-q", "-c", branch)
    ready["jira_key"] = None
    ready["branch"] = branch
    workflow.authorize(ready, ready["authorization"]["operations"])
    assert workflow.publish_check(ready)["status"] == "READY"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("git@github.com:canonical/charm-operator.git", "canonical/charm-operator"),
        ("https://github.com/me/charm-operator", "me/charm-operator"),
        ("ssh://git@github.com/me/charm-operator.git", "me/charm-operator"),
        ("https://gitlab.com/me/charm-operator.git", None),
    ],
)
def test_github_remote_parsing(url, expected):
    assert workflow.github_repo(url) == expected


def test_preflight_clean_repo_creates_branch(repo):
    result = workflow.preflight(repo, "main", BRANCH, "origin")
    assert result["status"] == "OK"
    assert result["branch"]["action"] == "create"
    assert result["remotes"]["origin"]["github"] == "me/charm"


def test_preflight_blocks_on_staged_and_flags_uncommitted(repo):
    (repo / "README.md").write_text("changed\n")
    (repo / "notes").mkdir()
    (repo / "notes" / "todo.txt").write_text("x\n")
    assert workflow.preflight(repo, "main", BRANCH, "origin")["status"] == ("NEEDS_DECISION")
    run(repo, "add", "README.md")
    result = workflow.preflight(repo, "main", BRANCH, "origin")
    assert result["status"] == "BLOCKED"
    assert result["worktree"]["untracked"] == ["notes/todo.txt"]


def test_preflight_flags_existing_branch_with_unrelated_commits(repo):
    run(repo, "switch", "-q", "-c", BRANCH)
    (repo / "other.txt").write_text("unrelated\n")
    run(repo, "add", ".")
    run(repo, "commit", "-q", "-m", "unrelated work")
    run(repo, "switch", "-q", "main")
    result = workflow.preflight(repo, "main", BRANCH, "origin")
    assert result["status"] == "NEEDS_DECISION"
    assert result["branch"]["action"] == "use-existing"
    assert len(result["branch"]["commits_not_in_base"]) == 1


def test_preflight_blocks_unknown_remote_and_base(repo):
    result = workflow.preflight(repo, "track/9.9", BRANCH, "fork")
    assert result["status"] == "BLOCKED"
    assert len(result["blocked"]) == 2


def test_new_state_defaults_pr_to_upstream_and_commit_convention(repo):
    state = workflow.new_state(
        repo, "KF-1234", "my-component", "2.15.0", "2.16.0", "main", "origin"
    )
    assert state["pr"]["repo"] == "canonical/charm"
    assert state["push"]["head_repo"] == "me/charm"
    assert state["commit_message"] == "feat: upgrade my-component to 2.16.0"


def test_publish_check_ready_then_blocks_after_unvalidated_edit(repo, ready):
    assert workflow.publish_check(ready)["status"] == "READY"
    (repo / "src" / "charm.py").write_text("newer\n")
    reasons = workflow.publish_check(ready)["reasons"]
    assert "The current diff differs from the last validated diff." in reasons
    assert "The last review does not cover the current diff." in reasons


def preexisting(repo, state, content="pre-existing edit\n"):
    """Mark README.md as a captured pre-existing change and re-authorize."""
    (repo / "README.md").write_text(content)
    state["preexisting_changes"] = ["README.md"]
    workflow.authorize(state, state["authorization"]["operations"])


def test_publish_check_blocks_paths_outside_allowlist(repo, ready):
    (repo / "README.md").write_text("drive-by edit\n")
    reasons = workflow.publish_check(ready)["reasons"]
    assert any("outside the allowlist" in reason for reason in reasons)
    preexisting(repo, ready, "drive-by edit\n")
    assert workflow.publish_check(ready)["status"] == "READY"


def test_preexisting_exemption_is_bound_to_captured_content(repo, ready):
    preexisting(repo, ready)
    (repo / "README.md").write_text("edited after approval\n")
    reasons = workflow.publish_check(ready)["reasons"]
    assert any("preexisting" in reason for reason in reasons)


def test_publish_check_requires_exact_staging(repo, ready):
    preexisting(repo, ready)
    run(repo, "add", "src/charm.py")
    assert workflow.publish_check(ready)["status"] == "BLOCKED"
    assert workflow.publish_check(ready, "staged")["status"] == "BLOCKED"
    run(repo, "add", "tests/test_new.py")
    assert workflow.publish_check(ready, "staged")["status"] == "READY"
    run(repo, "add", "README.md")
    assert workflow.publish_check(ready, "staged")["status"] == "BLOCKED"


def test_publish_check_blocks_partially_staged_file(repo, ready):
    run(repo, "add", "src/charm.py", "tests/test_new.py")
    (repo / "src" / "charm.py").write_text("new\nmore\n")
    reasons = workflow.publish_check(ready, "staged")["reasons"]
    assert any("not fully staged" in reason for reason in reasons)


def test_committed_phase_checks_message_and_hook_changes(repo, ready):
    run(repo, "add", "src/charm.py", "tests/test_new.py")
    run(repo, "commit", "-q", "-m", "wip")
    reasons = workflow.publish_check(ready, "committed")["reasons"]
    assert any("commit message" in reason for reason in reasons)
    run(repo, "commit", "-q", "--amend", "-m", ready["commit_message"])
    assert workflow.publish_check(ready, "committed")["status"] == "READY"
    (repo / "src" / "charm.py").write_text("hook rewrote this\n")
    run(repo, "commit", "-q", "-a", "--amend", "-m", ready["commit_message"])
    reasons = workflow.publish_check(ready, "committed")["reasons"]
    assert "The current diff differs from the last validated diff." in reasons


def test_committed_unrelated_change_cannot_hide_behind_worktree(repo, ready):
    (repo / "README.md").write_text("unrelated\n")
    run(repo, "commit", "-q", "-am", "unrelated")
    (repo / "README.md").write_text("readme\n")
    reasons = workflow.publish_check(ready)["reasons"]
    assert any("Committed paths outside" in reason for reason in reasons)
    ready["preexisting_changes"] = ["README.md"]
    workflow.authorize(ready, ready["authorization"]["operations"])
    reasons = workflow.publish_check(ready)["reasons"]
    assert any("Committed paths outside" in reason for reason in reasons)


def test_dry_run_allows_local_commit_but_not_publishing(repo, ready):
    with pytest.raises(ValueError, match="cannot authorize"):
        workflow.authorize(ready, ["commit", "push"], dry_run=True)
    workflow.authorize(ready, ["create-branch", "edit", "commit"], dry_run=True)
    assert workflow.publish_check(ready)["status"] == "READY"
    run(repo, "add", "src/charm.py", "tests/test_new.py")
    run(repo, "commit", "-q", "-m", ready["commit_message"])
    result = workflow.publish_check(ready, "committed")
    assert result["status"] == "DRY_RUN"
    assert "do not push" in result["note"]


def test_legacy_dry_run_flag_blocks_publishing(repo, ready):
    ready["dry_run"] = True
    run(repo, "add", "src/charm.py", "tests/test_new.py")
    run(repo, "commit", "-q", "-m", ready["commit_message"])
    assert workflow.publish_check(ready, "pre-push")["status"] == "DRY_RUN"


@pytest.mark.parametrize("field", ["pr_title", "repo"])
def test_authorization_binds_title_and_repo(ready, tmp_path, field):
    if field == "pr_title":
        ready["pr"]["title"] = "something else"
    else:
        ready["repo"] = str(tmp_path)
    result = workflow.publish_check(ready)
    assert result["status"] == "BLOCKED"
    if field == "pr_title":
        assert any("pr_title" in reason for reason in result["reasons"])


def test_release_notes_are_required(ready):
    ready["release_notes"] = []
    reasons = workflow.publish_check(ready)["reasons"]
    assert any("release-note" in reason for reason in reasons)


def test_pr_body_surfaces_shared_resources_release_and_notes(ready):
    ready["shared_resources"] = [
        {
            "resource": "CRD `x.example.io`",
            "owner": "argo-controller",
            "note": "SSA force",
        }
    ]
    ready["release"] = {"plan": "New `4.17` track.", "backport": "none"}
    ready["release_notes"] = [{"summary": "New `--apply-strategy` flag", "url": "https://x"}]
    ready["manual_checks"] = ["Refreshed from 4.11 on Canonical K8s 1.32"]
    body = workflow.pr_body(ready)
    attention = body.split("## Needs reviewer attention")[1].split("\n## ")[0]
    assert attention.index("Must release together") < attention.index("Release:")
    assert "argo-controller also ships CRD `x.example.io` (SSA force)" in attention
    assert "apply-strategy" not in body
    assert "- [x] Refreshed from 4.11" in body.split("## Testing")[1]


def test_custom_commit_message_and_title(repo):
    state = workflow.new_state(
        repo,
        "KF-1",
        "c",
        "1",
        "2",
        "main",
        "origin",
        commit_message="KF-1: feat(c): upgrade to 2",
        pr_title="KF-1: feat(c): upgrade to 2",
    )
    assert state["commit_message"] == state["pr"]["title"] == "KF-1: feat(c): upgrade to 2"


def test_authorized_gist_must_be_linked_before_push(repo, ready):
    workflow.authorize(ready, ["commit", "push", "open-draft-pr", "create-gist"])
    run(repo, "add", "src/charm.py", "tests/test_new.py")
    run(repo, "commit", "-q", "-m", ready["commit_message"])
    assert workflow.publish_check(ready, "committed")["status"] == "READY"
    reasons = workflow.publish_check(ready, "pre-push")["reasons"]
    assert any("manifest-diff" in reason for reason in reasons)
    ready["manifest_diff"]["files"] = ["/run/c-1-to-2-crds.diff"]
    reasons = workflow.publish_check(ready, "pre-push")["reasons"]
    assert any("gist" in reason for reason in reasons)
    ready["manifest_diff"]["url"] = "https://gist.github.com/me/abc"
    assert workflow.publish_check(ready, "pre-push")["status"] == "READY"


CRD = """apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: widgets.example.io
spec:
  group: example.io
"""
DEPLOYMENT = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: controller
  namespace: kubeflow
spec:
  template:
    spec:
      containers:
      - image: controller:{tag}
"""


def test_manifest_diffs_split_crds_from_other_resources():
    old = CRD + "---\n" + DEPLOYMENT.format(tag="v1")
    new = (
        DEPLOYMENT.format(tag="v2")
        + "---\n"
        + CRD.replace("group: example.io", "group: example.io\n  scope: Cluster")
    )
    diffs = workflow.manifest_diffs(old, new, "old", "new")
    assert set(diffs) == {"crds", "resources"}
    assert "+  scope: Cluster" in diffs["crds"]
    assert "controller" not in diffs["crds"]
    assert "-      - image: controller:v1" in diffs["resources"]
    assert "+      - image: controller:v2" in diffs["resources"]
    assert "CustomResourceDefinition" not in diffs["resources"]
    assert diffs["crds"].startswith("--- old\n+++ new\n")


def test_manifest_diffs_ignore_document_order_and_skip_unchanged_groups():
    old = CRD + "---\n" + DEPLOYMENT.format(tag="v1")
    reordered = DEPLOYMENT.format(tag="v1") + "---\n" + CRD
    assert workflow.manifest_diffs(old, reordered, "a", "b") == {}
    changed = DEPLOYMENT.format(tag="v2") + "---\n" + CRD
    assert set(workflow.manifest_diffs(old, changed, "a", "b")) == {"resources"}


def test_manifest_diff_cli_writes_files_and_records_state(ready, tmp_path):
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    state_path = run_dir / "state.json"
    state_path.write_text(json.dumps(ready))
    old, new = tmp_path / "old.yaml", tmp_path / "new.yaml"
    old.write_text(CRD + "---\n" + DEPLOYMENT.format(tag="v1"))
    new.write_text(
        CRD.replace("example.io\n", "example.io\n  scope: Cluster\n", 1)
        + "---\n"
        + DEPLOYMENT.format(tag="v2")
    )
    args = ["manifest-diff", "--state", str(state_path), "--old", str(old)]
    assert workflow.main([*args, "--new", str(new)]) == 0
    state = json.loads(state_path.read_text())
    names = [Path(path).name for path in state["manifest_diff"]["files"]]
    assert names == [
        "my-component-2.15.0-to-2.16.0-crds.diff",
        "my-component-2.15.0-to-2.16.0-resources.diff",
    ]
    assert "--- my-component 2.15.0" in (run_dir / names[0]).read_text()
    new.write_text(CRD + "---\n" + DEPLOYMENT.format(tag="v2"))
    assert workflow.main([*args, "--new", str(new)]) == 0
    state = json.loads(state_path.read_text())
    assert [Path(p).name for p in state["manifest_diff"]["files"]] == [names[1]]
    assert not (run_dir / names[0]).exists()


def test_authorization_is_bound_to_push_destination(repo, ready):
    run(repo, "remote", "set-url", "origin", "git@github.com:someone-else/charm.git")
    reasons = workflow.publish_check(ready)["reasons"]
    assert any("push_urls" in reason for reason in reasons)
    with pytest.raises(ValueError, match="push"):
        workflow.authorize(ready, ["commit", "open-draft-pr"])


def test_preflight_blocks_ambiguous_push_urls(repo):
    run(repo, "remote", "set-url", "--add", "--push", "origin", "git@github.com:a/b.git")
    run(repo, "remote", "set-url", "--add", "--push", "origin", "git@github.com:c/d.git")
    assert workflow.preflight(repo, "main", BRANCH, "origin")["status"] == "BLOCKED"


@pytest.mark.parametrize("change", ["mode", "symlink", "deleted-marker"])
def test_fingerprint_distinguishes_entry_types(repo, change):
    base = workflow.resolve_commit(repo, "HEAD")
    allowlist = ["src/"]
    target = repo / "src" / "charm.py"
    if change == "mode":
        target.write_text("new\n")
        before = workflow.fingerprint(repo, base, allowlist)
        target.chmod(0o755)
    elif change == "symlink":
        target.unlink()
        target.symlink_to("a")
        before = workflow.fingerprint(repo, base, allowlist)
        target.unlink()
        target.symlink_to("b")
    else:
        target.unlink()
        before = workflow.fingerprint(repo, base, allowlist)
        target.write_text("<deleted>")
    assert workflow.fingerprint(repo, base, allowlist) != before


def test_special_character_paths_are_handled(repo, ready):
    name = "tests/t\u00e9st\twith tab.py"
    (repo / name).write_text("x\n")
    print_ = workflow.fingerprint(repo, ready["base"]["commit"], ready["allowlist"])
    ready["validation"]["fingerprint"] = print_
    ready["review"]["rounds"][-1]["fingerprint"] = print_
    assert workflow.publish_check(ready)["status"] == "READY"
    run(repo, "add", "-A", "src", "tests")
    assert workflow.publish_check(ready, "staged")["status"] == "READY"


def test_preflight_does_not_rewrite_the_index(repo):
    index = repo / ".git" / "index"
    before = index.read_bytes()
    (repo / "README.md").write_text("readme\n")
    workflow.preflight(repo, "main", BRANCH, "origin")
    assert index.read_bytes() == before


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("user_confirmed", False),
        ("unit", "FAIL"),
        ("integration_collection", "FAIL"),
        ("review_status", "FAIL"),
        ("no_review", None),
        ("authorization", {"granted": False}),
    ],
)
def test_publish_check_gates(ready, field, value):
    if field == "user_confirmed":
        ready["user_confirmed"] = value
    elif field in {"unit", "integration_collection"}:
        ready["validation"][field] = value
    elif field == "review_status":
        ready["review"]["rounds"][-1]["status"] = value
    elif field == "no_review":
        ready["review"]["rounds"] = []
    else:
        ready["authorization"] = value
    assert workflow.publish_check(ready)["status"] == "BLOCKED"


def test_user_may_publish_with_open_findings_which_are_surfaced(ready):
    ready["review"]["rounds"][-1].update(
        status="FAIL",
        findings=[
            {"id": "R3-1", "severity": "major", "summary": "UID unverified"},
            {"id": "R3-2", "summary": "Fixed", "status": "resolved"},
        ],
    )
    ready["review"]["publish_with_open_findings"] = True
    assert workflow.publish_check(ready)["status"] == "READY"
    body = workflow.pr_body(ready)
    attention = body.split("## Needs reviewer attention")[1].split("##")[0]
    assert "**Open review finding:** UID unverified" in attention
    assert "R3-2" not in body


def test_preexisting_unit_failures_need_acknowledgement(ready):
    ready["validation"]["unit"] = "PREEXISTING_FAILURES"
    assert workflow.publish_check(ready)["status"] == "BLOCKED"
    ready["validation"]["preexisting_failures_acknowledged"] = True
    assert workflow.publish_check(ready)["status"] == "READY"
    assert "pre-existing" in workflow.pr_body(ready)


def test_pr_body_is_the_fixed_four_section_template(ready):
    ready["validation"]["commands"] = [
        {"command": "tox -e unit", "result": "PASS", "details": "12 passed"}
    ]
    ready["validation"]["integration_variants"] = ["standalone", "ambient"]
    ready["not_applied"] = [
        {"delta": "Secure metrics", "reason": "COS needs HTTP", "behavioral": True},
        {"delta": "Upstream labels", "reason": "charm naming"},
    ]
    body = workflow.pr_body(ready)
    titles = [line for line in body.splitlines() if line.startswith("## ")]
    assert titles == [
        "## Summary",
        "## Changes",
        "## Needs reviewer attention",
        "## Testing",
    ]
    for internal in (
        "fingerprint",
        "tox -e unit",
        "round(s)",
        "Adapter",
        "manifest diff",
    ):
        assert internal not in body
    assert "Upstream: 2.15.0 → 2.16.0" in body
    assert "- [x] Integration tests collect (standalone, ambient)" in body
    assert body.rstrip().endswith(workflow.INTEGRATION_NOTE)
    assert "**Not applied:** Secure metrics (COS needs HTTP)" in body
    assert "Upstream labels" not in body
    workflow.authorize(ready, ["commit", "push", "open-draft-pr", "create-gist"])
    assert "manifest diff: link added at publication" in workflow.pr_body(ready)
    ready["manifest_diff"]["url"] = "https://gist.github.com/me/abc"
    ready["release_notes_url"] = "https://example.com/notes"
    assert (
        "([manifest diff](https://gist.github.com/me/abc) · "
        "[release notes](https://example.com/notes))"
    ) in workflow.pr_body(ready)
    ready["changes"] = []
    with pytest.raises(ValueError):
        workflow.pr_body(ready)


def test_init_run_refuses_target_and_overwrite(repo, tmp_path, capsys):
    args = ["--repo", str(repo), "--jira", "KF-1", "--component", "my-component"]
    args += ["--old", "1", "--new", "2", "--base", "main"]
    with pytest.raises(ValueError, match="outside"):
        workflow.main(["init-run", "--run-dir", str(repo / "run"), *args])
    run_dir = tmp_path / "runs" / "one"
    assert workflow.main(["init-run", "--run-dir", str(run_dir), *args]) == 0
    state = json.loads((run_dir / "state.json").read_text())
    assert state["branch"] == "KF-1-upgrade-my-component-1-to-2"
    with pytest.raises(FileExistsError):
        workflow.main(["init-run", "--run-dir", str(run_dir), *args])


def test_pr_body_rerenders_only_inside_run_dir(ready, tmp_path):
    state_path = tmp_path / "run" / "state.json"
    state_path.parent.mkdir()
    state_path.write_text(json.dumps(ready))
    body = state_path.parent / "pr-body.md"
    for _ in range(2):
        assert workflow.main(["pr-body", "--state", str(state_path), "--output", str(body)]) == 0
    outside = tmp_path / "pr-body.md"
    outside.write_text("user file\n")
    with pytest.raises(FileExistsError):
        workflow.main(["pr-body", "--state", str(state_path), "--output", str(outside)])
