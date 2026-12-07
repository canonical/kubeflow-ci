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
