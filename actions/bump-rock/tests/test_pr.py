# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""Tests for PR metadata, branch naming, and the body template."""

import re

from src import pr, repair, urls

OLD_REF = urls.UpstreamRef(
    org="kserve", repo="kserve", ref="v0.17.0", path="python/pmml.Dockerfile"
)
NEW_REF = urls.UpstreamRef(
    org="kserve", repo="kserve", ref="v0.18.0", path="python/pmml.Dockerfile"
)


def _result(ref, repaired_from=None):
    return repair.ValidationResult(ref=ref, ok=True, repaired_from=repaired_from)


def test_branch_name_basic():
    assert pr.branch_name("pmmlserver", "v0.18.0") == "chore/bump-pmmlserver-to-v0.18.0"


def test_branch_name_with_suffix_unused_when_unique():
    name = pr.branch_name_with_suffix("pmmlserver", "v0.18.0", existing=["main"])
    assert name == "chore/bump-pmmlserver-to-v0.18.0"


def test_branch_name_with_suffix_appends_timestamp_on_collision():
    name = pr.branch_name_with_suffix(
        "pmmlserver",
        "v0.18.0",
        existing=["main", "chore/bump-pmmlserver-to-v0.18.0"],
    )
    assert name.startswith("chore/bump-pmmlserver-to-v0.18.0-")
    suffix = name.removeprefix("chore/bump-pmmlserver-to-v0.18.0-")
    assert suffix.isdigit()


def test_commit_message_and_pr_title_match():
    assert pr.commit_message("pmml", "v0.18.0") == "chore(pmml): bump to v0.18.0"
    assert pr.pr_title("pmml", "v0.18.0") == pr.commit_message("pmml", "v0.18.0")


def test_build_metadata_round_trip():
    md = pr.build_metadata(
        rock_name="pmmlserver",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF), _result(NEW_REF))],
        model="moonshotai/kimi-k2",
        attempts=1,
        sanity_envs_run=["pack", "sanity"],
        skip_tox=False,
    )
    assert md["rock_name"] == "pmmlserver"
    assert md["target_version"] == "v0.18.0"
    assert md["based_on"][0]["old_url"] == OLD_REF.blob_url()
    assert md["based_on"][0]["new_url"] == NEW_REF.blob_url()
    assert md["based_on"][0]["old_repaired_from"] is None
    assert md["based_on"][0]["new_repaired_from"] is None
    assert md["model"] == "moonshotai/kimi-k2"
    assert md["sanity_envs_run"] == ["pack", "sanity"]
    assert md["skip_tox"] is False
    assert md["based_on"][0]["compare_url"] == (
        "https://github.com/kserve/kserve/compare/v0.17.0...v0.18.0"
    )


def test_build_metadata_captures_repair_history():
    broken_old = urls.UpstreamRef(
        org="kserve", repo="kserve", ref="v0.17.0", path="wrongdir/pmml.Dockerfile"
    )
    md = pr.build_metadata(
        rock_name="pmml",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF, repaired_from=broken_old), _result(NEW_REF))],
        model="x",
        attempts=1,
        sanity_envs_run=[],
        skip_tox=True,
    )
    assert md["based_on"][0]["old_repaired_from"] == broken_old.blob_url()
    assert md["based_on"][0]["new_repaired_from"] is None


def _happy_metadata(**overrides):
    md = pr.build_metadata(
        rock_name="pmmlserver",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF), _result(NEW_REF))],
        model="moonshotai/kimi-k2",
        attempts=2,
        sanity_envs_run=["pack", "export-to-docker", "sanity"],
        skip_tox=False,
    )
    md.update(overrides)
    return md


def test_pr_body_happy_path_has_no_follow_ups():
    body = pr.pr_body(_happy_metadata())
    assert "## Summary" in body
    assert "from `0.17.0` to upstream `v0.18.0`" in body
    assert OLD_REF.blob_url() in body
    assert NEW_REF.blob_url() in body
    assert "moonshotai/kimi-k2" in body
    assert "in 2 attempts." in body
    assert "tox -e pack" in body
    assert "Needs reviewer attention" not in body
    assert "AI-generated" in body
    assert body.endswith("\n")


def test_pr_body_labels_multiple_dockerfiles_by_path_without_hash_numbers():
    other_old = urls.UpstreamRef(
        org="kserve", repo="kserve", ref="v0.17.0", path="base/Dockerfile"
    )
    other_new = other_old.with_ref("v0.18.0")
    md = pr.build_metadata(
        rock_name="pmmlserver",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[
            (_result(other_old), _result(other_new, repaired_from=other_new)),
            (_result(OLD_REF), _result(NEW_REF)),
        ],
        model="m",
        attempts=1,
        sanity_envs_run=[],
        skip_tox=True,
        dockerfile_diffs=["-a\n+b", "-c\n+d"],
    )
    body = pr.pr_body(md)
    assert re.search(r"#\d", body) is None
    assert "- `base/Dockerfile`: [`v0.17.0`]" in body
    assert "<summary><code>python/pmml.Dockerfile</code> diff</summary>" in body
    assert "URL for `base/Dockerfile` (new) is not the old URL at the new ref" in body


def test_pr_body_skip_tox_notes_it():
    body = pr.pr_body(_happy_metadata(skip_tox=True, sanity_envs_run=[]))
    assert "Sanity tests were skipped" in body


def test_pr_body_sanity_failure_shows_warning_and_log_tail():
    md = _happy_metadata(
        sanity_ok=False,
        sanity_failure={
            "error": "sanity tests failed after 3 attempts; last failing env: pack",
            "attempts": [
                {
                    "attempt": 1,
                    "envs_run": ["pack"],
                    "failed_env": "pack",
                    "returncode": 1,
                    "timed_out": False,
                    "log_tail": "boom!\ntraceback line\n",
                }
            ],
        },
    )
    body = pr.pr_body(md)
    assert "Sanity tests did not pass" in body
    assert "draft" in body
    assert "## What did not pass" in body
    assert "tox -e pack" in body
    assert "boom!" in body
    assert "traceback line" in body
    # The log lives inside a collapsed <details> block so the PR body
    # isn't flooded by hundreds of log lines.
    assert "<details>" in body
    assert "<summary>" in body
    assert "</details>" in body
    assert body.isascii()


def test_pr_body_surfaces_validator_errors_when_generate_failed():
    md = _happy_metadata(
        sanity_ok=False,
        sanity_failure={
            "error": "LLM could not produce a rockcraft.yaml that passed validators",
            "attempts": [
                {
                    "attempt": 1,
                    "envs_run": [],
                    "failed_env": None,
                    "returncode": None,
                    "timed_out": False,
                    "log_tail": "",
                    "validator_errors": [
                        "output diverges from the original rockcraft.yaml "
                        "in lines that are not version / source-tag changes.\n"
                        "  -mkdir foo\n  +mkdir bar",
                    ],
                }
            ],
        },
    )
    body = pr.pr_body(md)
    assert "validators rejected the model's output" in body
    assert "diverges from the original" in body
    assert "+mkdir bar" in body


def test_build_metadata_records_sanity_failure_payload():
    failure = {"error": "x", "attempts": []}
    md = pr.build_metadata(
        rock_name="pmml",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF), _result(NEW_REF))],
        model="x",
        attempts=3,
        sanity_envs_run=[],
        skip_tox=False,
        sanity_ok=False,
        sanity_failure=failure,
    )
    assert md["sanity_ok"] is False
    assert md["sanity_failure"] == failure


def test_pr_body_links_workflow_run_when_set():
    md = _happy_metadata(
        workflow_run_url="https://github.com/canonical/kubeflow-ci/actions/runs/42"
    )
    body = pr.pr_body(md)
    assert "GitHub Actions run" in body
    assert "https://github.com/canonical/kubeflow-ci/actions/runs/42" in body


def test_pr_body_omits_workflow_run_when_unset():
    body = pr.pr_body(_happy_metadata())
    assert "GitHub Actions run" not in body


def test_pr_body_renders_model_summary_changes_and_notes():
    md = _happy_metadata(
        summary="Upstream now derives the Argo CLI version from `go.mod`.",
        changes=[
            {
                "reason": "Updated `source-tag` in the `builder` part",
                "lines": ["+  source-tag: 2"],
            },
            {"reason": "Derived `ARGO_VERSION` from <go.mod>", "lines": ["+  go list -m"]},
        ],
        reviewer_notes=[
            {"kind": "dropped_deviation", "detail": "- ARGO_VERSION: v3.7.17\nsee issue 58"},
            {"kind": "test_suggestion", "detail": "check /bin/argo"},
        ],
    )
    body = pr.pr_body(md)
    assert "Upstream now derives the Argo CLI version from `go.mod`." in body
    # Reviewer attention comes before the change list.
    assert body.index("## Needs reviewer attention") < body.index("## Changes")
    assert (
        "**Dropped local deviation from upstream**\n\n- ARGO_VERSION: v3.7.17\nsee issue 58"
        in body
    )
    assert "**Suggested test / tox change (not applied)**\n\ncheck /bin/argo" in body
    assert (
        "- Updated `source-tag` in the `builder` part\n"
        "- Derived `ARGO_VERSION` from <go.mod>\n" in body
    )
    assert "```diff\n+  go list -m" not in body


def test_pr_body_links_compare_and_embeds_dockerfile_diff():
    md = pr.build_metadata(
        rock_name="pmml",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF), _result(NEW_REF))],
        model="x",
        attempts=1,
        sanity_envs_run=[],
        skip_tox=True,
        dockerfile_diffs=["--- v0.17.0\n+++ v0.18.0\n-FROM a\n+FROM b"],
    )
    body = pr.pr_body(md)
    assert (
        "[compare `v0.17.0...v0.18.0`](https://github.com/kserve/kserve/compare/v0.17.0...v0.18.0)"
        in body
    )
    assert "<summary>Dockerfile diff</summary>\n\n```diff\n--- v0.17.0" in body
    assert "in 1 attempt." in body
    assert body.isascii()


def test_pr_body_happy_path_omits_model_sections():
    body = pr.pr_body(_happy_metadata())
    assert "## Changes" not in body


def test_build_metadata_records_workflow_run_url():
    md = pr.build_metadata(
        rock_name="pmml",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF), _result(NEW_REF))],
        model="x",
        attempts=1,
        sanity_envs_run=[],
        skip_tox=True,
        workflow_run_url="https://github.com/o/r/actions/runs/1",
    )
    assert md["workflow_run_url"] == "https://github.com/o/r/actions/runs/1"


def test_pr_body_surfaces_repair_in_follow_ups():
    broken = urls.UpstreamRef(
        org="kserve", repo="kserve", ref="v0.17.0", path="wrongdir/pmml.Dockerfile"
    )
    md = pr.build_metadata(
        rock_name="pmmlserver",
        old_version="0.17.0",
        target_version="v0.18.0",
        resolved_pairs=[(_result(OLD_REF, repaired_from=broken), _result(NEW_REF))],
        model="x",
        attempts=1,
        sanity_envs_run=["pack", "sanity"],
        skip_tox=False,
    )
    body = pr.pr_body(md)
    assert "Needs reviewer attention" in body
    assert broken.blob_url() in body
    assert OLD_REF.blob_url() in body
