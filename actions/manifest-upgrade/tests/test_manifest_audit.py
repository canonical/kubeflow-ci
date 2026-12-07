"""Tests for read-only manifest accounting."""

import importlib.util
import re
from pathlib import Path

import pytest
import yaml

SPEC = importlib.util.spec_from_file_location(
    "manifest_audit", Path(__file__).parents[1] / "src" / "manifest_audit.py"
)
audit = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(audit)

RESOURCE = """apiVersion: v1
kind: ConfigMap
metadata:
  name: settings
data:
  setting: old
"""
OTHER = """apiVersion: v1
kind: Service
metadata:
  name: api
"""


def test_document_order_is_irrelevant():
    assert audit.compare_resources(RESOURCE + "---\n" + OTHER, OTHER + "---\n" + RESOURCE) == []


def test_changed_setting_is_unresolved():
    changes = audit.compare_resources(RESOURCE, RESOURCE.replace("setting: old", "setting: new"))
    assert len(changes) == 1
    assert changes[0]["change"] == "modified"
    assert changes[0]["disposition"] == "needs-human-decision"
    assert changes[0]["fields"] == [
        {
            "operation": "replace",
            "path": "/data/setting",
            "before": "old",
            "after": "new",
        }
    ]


def test_field_changes_preserve_missing_null_and_escape_pointer():
    fields = audit.field_changes({"removed": None}, {"a~/b": None})
    assert {"operation": "add", "path": "/a~0~1b", "after": None} in fields
    assert {"operation": "remove", "path": "/removed", "before": None} in fields


def test_field_changes_preserve_list_order_and_scalar_types():
    assert len(audit.field_changes(["first", "second"], ["second", "first"])) == 2
    assert audit.field_changes({"enabled": True}, {"enabled": 1})[0]["path"] == "/enabled"


def test_upstream_image_is_proposed_without_canonical_translation():
    record = audit.image_record("driver", {"value": "ghcr.io/kubeflow/kfp-driver:2.16.0"}, "old")
    assert record["target_image"] == "ghcr.io/kubeflow/kfp-driver:2.16.0"
    assert record["disposition"] == "needs-human-decision"
    assert audit.image_record("driver", {"valueFrom": {}}, "old")["target_image"] is None


def test_upstream_summary_reports_values_and_explicit_scope():
    report = {
        "baseline_provenance": {"upstream_commit": "old"},
        "target_provenance": {"upstream_commit": "new", "build_path": "base"},
        "resource_changes": audit.compare_resources(RESOURCE, RESOURCE.replace("old", "new")),
    }
    summary = audit.upstream_changes_summary(report)
    assert "/data/setting" in summary
    assert '"old"' in summary and '"new"' in summary
    assert "not a complete upstream source/release changelog" in summary


@pytest.mark.parametrize(
    ("relative_path", "tools"),
    [
        ("SKILL.md", None),
        ("agents/manifest-upgrade-planner.agent.md", ["read", "search"]),
        ("agents/manifest-upgrade-reviewer.agent.md", ["read", "search"]),
        (
            "agents/manifest-upgrade-implementer.agent.md",
            ["read", "search", "edit", "execute"],
        ),
    ],
)
def test_workflow_frontmatter_and_agent_tools(relative_path, tools):
    path = Path(__file__).parents[1] / relative_path
    text = path.read_text()
    assert text.startswith("---\n")
    frontmatter, separator, body = text[4:].partition("\n---\n")
    assert separator and body.strip()
    metadata = yaml.safe_load(frontmatter)
    assert metadata["description"]
    if path.name == "SKILL.md":
        assert metadata["name"] == path.parent.name
    else:
        assert metadata["tools"] == tools
        assert metadata["agents"] == []


def test_skill_relative_links_resolve():
    base = Path(__file__).parents[1]
    text = (base / "SKILL.md").read_text()
    links = re.findall(r"\]\((?!https?:)([^)#]+)\)", text)
    assert links
    for link in links:
        assert (base / link).is_file(), link


def test_duplicate_resources_fail():
    with pytest.raises(ValueError, match="Duplicate"):
        audit.resource_inventory(RESOURCE + "---\n" + RESOURCE)


@pytest.mark.parametrize("status", [None, "NOT_RUN", "BLOCKED", "FAIL"])
def test_integration_must_pass(status):
    checks = {"lint": "PASS", "unit": "PASS", "integration": status}
    assert audit.approval_status([], checks) == "BLOCKED"


def test_unaccounted_changes_block_review():
    checks = dict.fromkeys(["lint", "unit", "integration"], "PASS")
    assert audit.approval_status([{"disposition": "needs-human-decision"}], checks) == "BLOCKED"


def test_resolved_changes_require_evidence():
    checks = dict.fromkeys(["lint", "unit", "integration"], "PASS")
    change = {"disposition": "exclude-with-reason"}
    assert audit.approval_status([change], checks) == "BLOCKED"
    change["evidence"] = "CONTRIBUTING.md: cache-server is intentionally excluded"
    assert audit.approval_status([change], checks) == "ELIGIBLE_FOR_HUMAN_REVIEW"


def test_local_environment_is_not_executed():
    source = """
raise RuntimeError("must not execute")
def _generate_environment(self):
    env_vars = {"STATIC": "value", "DYNAMIC": self.config["value"]}
    return env_vars
"""
    result = audit.local_environment(source)
    assert result["STATIC"]["value"] == "value"
    assert result["DYNAMIC"]["literal"] is False


def test_configmap_environment_and_explicit_override():
    container = {
        "envFrom": [{"configMapRef": {"name": "settings"}}],
        "env": [{"name": "SETTING", "value": "explicit"}],
    }
    configmap = {
        "kind": "ConfigMap",
        "metadata": {"name": "settings", "namespace": "kubeflow"},
        "data": {"SETTING": "default", "OTHER": "retained"},
    }
    assert audit.upstream_environment(container, [configmap], "kubeflow") == {
        "SETTING": {"value": "explicit"},
        "OTHER": {"value": "retained"},
    }


def test_missing_envfrom_fails_closed():
    with pytest.raises(ValueError, match="Cannot resolve"):
        audit.upstream_environment({"envFrom": [{"secretRef": {"name": "secret"}}]}, [], "")


def test_rbac_rule_order_is_irrelevant():
    assert audit.canonical_rbac({"verbs": ["get", "list"]}) == audit.canonical_rbac(
        {"verbs": ["list", "get"]}
    )


def test_command_failure_preserves_stderr(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        audit.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=1, stdout="", stderr="renderer failed"),
    )
    with pytest.raises(RuntimeError, match="renderer failed"):
        audit.run_command(["kustomize", "build"], Path("."))


def test_audit_rejects_wrong_commit_before_render(monkeypatch, tmp_path):
    monkeypatch.setattr(audit, "run_command", lambda command, cwd: "actual-commit")
    with pytest.raises(ValueError, match="HEAD does not match"):
        audit.audit_api(tmp_path, tmp_path, "expected-commit", tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_audit_rejects_dirty_upstream_before_render(monkeypatch, tmp_path):
    monkeypatch.setattr(
        audit,
        "run_command",
        lambda command, cwd: ("expected-commit" if "rev-parse" in command else " M manifest.yaml"),
    )
    with pytest.raises(ValueError, match="must be clean"):
        audit.audit_api(tmp_path, tmp_path, "expected-commit", tmp_path / "output")
    assert not (tmp_path / "output").exists()


def test_audit_requires_explicit_target(monkeypatch):
    monkeypatch.setattr(
        "sys.argv",
        [
            "manifest_audit.py",
            "audit-api",
            "--upstream",
            ".",
            "--upstream-commit",
            "sha",
            "--output",
            "output",
        ],
    )
    with pytest.raises(SystemExit) as error:
        audit.main()
    assert error.value.code == 2


@pytest.mark.parametrize("checkout", ["target", "upstream"])
def test_audit_rejects_output_in_source_checkout(monkeypatch, tmp_path, checkout):
    monkeypatch.setattr(
        audit,
        "run_command",
        lambda command, cwd: "expected-commit" if "rev-parse" in command else "",
    )
    output = tmp_path / checkout / "output"
    with pytest.raises(ValueError, match="Output must be outside"):
        audit.audit_api(tmp_path / "target", tmp_path / "upstream", "expected-commit", output)
    assert not output.exists()


def api_report(upstream_value, local_value="charm-value"):
    return {
        "provenance": {
            "local_commit": "old-charm",
            "local_files_sha256": {"config": "sha"},
        },
        "records": [
            {
                "category": "environment",
                "name": "SETTING",
                "upstream": upstream_value,
                "local": local_value,
                "evidence": "charm.py:env_vars",
                "disposition": "needs-human-decision",
            }
        ],
    }


def test_upgrade_ignores_preexisting_difference():
    assert audit.compare_api_audits(api_report("old"), api_report("old")) == []


def test_upgrade_preserves_local_adaptation_and_upstream_delta():
    changes = audit.compare_api_audits(api_report("old"), api_report("new"))
    assert len(changes) == 1
    assert changes[0]["before"] == "old"
    assert changes[0]["after"] == "new"
    assert changes[0]["local"] == "charm-value"
    assert changes[0]["disposition"] == "needs-human-decision"


@pytest.mark.parametrize("field", ["local_commit", "local_files_sha256"])
def test_upgrade_rejects_changed_local_inputs(field):
    baseline = api_report("old")
    target = api_report("new")
    target["provenance"][field] = "changed"
    with pytest.raises(ValueError, match="Local inputs changed"):
        audit.compare_api_audits(baseline, target)


def test_upgrade_detects_added_and_removed_fields():
    empty = api_report("unused")
    empty["records"] = []
    assert audit.compare_api_audits(empty, api_report("new"))[0]["before"] is None
    removed = audit.compare_api_audits(api_report("old"), empty)[0]
    assert removed["after"] is None
    assert removed["disposition"] == "needs-human-decision"


def test_upgrade_rejects_output_inside_either_upstream(monkeypatch, tmp_path):
    def unexpected_audit(*args):
        pytest.fail("Should reject unsafe output before running audits")

    monkeypatch.setattr(audit, "audit_api", unexpected_audit)
    for name in ("baseline", "target", "repo"):
        with pytest.raises(ValueError, match="Output must be outside"):
            audit.upgrade_api(
                tmp_path / "repo",
                tmp_path / "baseline",
                "old",
                tmp_path / "target",
                "new",
                tmp_path / name / "output",
            )


def test_upgrade_summary_exposes_incomplete_validation():
    report = {
        "baseline_provenance": {"upstream_commit": "old"},
        "target_provenance": {
            "local_commit": "charm",
            "upstream_commit": "new",
            "build_path": "base",
        },
        "changes": audit.compare_api_audits(api_report("old"), api_report("new")),
        "resource_changes": audit.compare_resources(RESOURCE, RESOURCE.replace("old", "new")),
        "checks": {"lint": "NOT_RUN", "unit": "NOT_RUN", "integration": "NOT_RUN"},
        "approval": "BLOCKED",
        "limitations": ["Partial mapping only"],
    }
    summary = audit.upgrade_summary(report)
    assert "environment/SETTING" in summary
    assert "ConfigMap" in summary
    assert "integration: NOT_RUN" in summary
    assert "**BLOCKED**" in summary
    assert "Partial mapping only" in summary
