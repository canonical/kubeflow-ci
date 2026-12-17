"""Tests for read-only manifest accounting."""

import hashlib
import importlib.util
import json
import re
import sys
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


IDENTITY = ["v1", "ConfigMap", "", "settings"]


def mapping(**overrides):
    entry = {
        "id": "settings",
        "evidence": ["upstream.yaml and charm template"],
        **{side: [IDENTITY] for side in audit.SIDES},
    }
    entry.update(overrides)
    return {"mappings": [entry]}


def test_reconcile_compares_all_three_sides_and_preserves_raw_diffs():
    changed = RESOURCE.replace("setting: old", "setting: new")
    report = audit.reconcile(
        dict(
            old_upstream=RESOURCE,
            new_upstream=changed,
            old_charm=RESOURCE,
            final_charm=changed,
        ),
        mapping(),
    )
    comparisons = report["mappings"][0]["comparisons"]
    assert comparisons["upstream_change"]["fields"][0]["path"] == "/data/setting"
    assert comparisons["charm_change"]["fields"][0]["after"] == "new"
    assert comparisons["final_discrepancy"]["fields"] == []
    assert comparisons["final_discrepancy"]["disposition"] == "unresolved"
    assert report["raw_diffs"]["upstream_change"] == audit.compare_resources(RESOURCE, changed)
    assert report["coverage_gaps"] == []


def test_reconcile_reports_unmapped_missing_ambiguous_and_nonrenderable():
    inputs = dict.fromkeys(audit.SIDES, RESOURCE + "---\n" + OTHER)
    first = mapping(
        new_upstream=[IDENTITY, ["v1", "Service", "", "api"]],
        old_charm=[],
        final_charm=[["v1", "ConfigMap", "", "missing"]],
        implementation=["charm.py: relation-derived configuration"],
    )["mappings"][0]
    second = mapping(id="other")["mappings"][0]
    report = audit.reconcile(inputs, {"mappings": [first, second]})
    assert {gap["type"] for gap in report["coverage_gaps"]} >= {
        "unmapped",
        "missing",
        "ambiguous",
        "not_one_to_one",
    }
    assert report["mappings"][0]["implementation"] == ["charm.py: relation-derived configuration"]
    assert report["mappings"][0]["comparisons"] == {}
    assert set(report["mappings"][1]["comparisons"]) == {"charm_change"}


def test_reconcile_empty_render_is_a_coverage_gap():
    report = audit.reconcile(dict.fromkeys(audit.SIDES, ""), {"mappings": []})
    assert len(report["coverage_gaps"]) == 4
    assert all(gap["type"] == "empty_inventory" for gap in report["coverage_gaps"])


@pytest.mark.parametrize(
    "document",
    [
        {},
        {"mappings": "wrong"},
        mapping(evidence=[]),
        mapping(old_upstream=[["v1", "ConfigMap"]]),
        mapping(unexpected=True),
        {"mappings": mapping()["mappings"] * 2},
    ],
)
def test_reconcile_rejects_invalid_mappings(document):
    with pytest.raises(ValueError):
        audit.reconcile(dict.fromkeys(audit.SIDES, RESOURCE), document)


def test_semantic_rbac_preserves_constraints_without_wildcard_equivalence():
    role = yaml.safe_load(
        """apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata: {name: sample}
rules:
  - apiGroups: ["", events.k8s.io]
    resources: [events, pods]
    verbs: [get, list]
    resourceNames: [allowed]
  - nonResourceURLs: [/healthz]
    verbs: [get]
"""
    )
    reordered = yaml.safe_load(yaml.safe_dump(role))
    reordered["rules"].reverse()
    reordered["rules"][1]["apiGroups"].reverse()
    reordered["rules"][1]["verbs"].reverse()
    assert audit._rbac_difference(role, reordered) == {
        "added_rules": [],
        "removed_rules": [],
    }
    changed = yaml.safe_load(yaml.safe_dump(reordered))
    changed["rules"][1]["resourceNames"] = ["*"]
    changed["rules"][0]["nonResourceURLs"] = ["/*"]
    difference = audit._rbac_difference(role, changed)
    assert len(difference["added_rules"]) == len(difference["removed_rules"]) == 2
    assert audit.field_changes(role, reordered)


def test_reconcile_adds_semantic_rbac_without_hiding_raw_changes():
    role = """apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata: {name: sample}
rules:
- apiGroups: [""]
  resources: [pods]
  verbs: [get, list]
"""
    identity = ["rbac.authorization.k8s.io/v1", "Role", "", "sample"]
    reordered = role.replace("[get, list]", "[list, get]")
    inputs = dict.fromkeys(audit.SIDES, role)
    inputs["new_upstream"] = reordered
    report = audit.reconcile(inputs, mapping(**{side: [identity] for side in audit.SIDES}))
    comparison = report["mappings"][0]["comparisons"]["upstream_change"]
    assert comparison["fields"]
    assert comparison["rbac"] == {"added_rules": [], "removed_rules": []}
    assert report["raw_diffs"]["upstream_change"]


def test_reconcile_cli_reads_explicit_mapping_and_four_inputs(tmp_path, monkeypatch, capsys):
    source = tmp_path / "manifest.yaml"
    content = RESOURCE.replace("\n", "\r\n").encode()
    source.write_bytes(content)
    mappings = tmp_path / "mappings.yaml"
    mappings.write_text(yaml.safe_dump(mapping()))
    arguments = ["manifest_audit.py", "reconcile", "--mappings", str(mappings)]
    for side in audit.SIDES:
        arguments.extend(["--" + side.replace("_", "-"), str(source)])
    monkeypatch.setattr(sys, "argv", arguments)
    audit.main()
    report = json.loads(capsys.readouterr().out)
    assert report["coverage_gaps"] == []
    assert len(report["inputs"]) == 4
    assert report["inputs"]["old_upstream"] == hashlib.sha256(content).hexdigest()
    assert report["mappings"][0]["comparisons"]["final_discrepancy"]["fields"] == []
