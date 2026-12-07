"""Generic comparison of rendered Kubernetes manifests.

Compares two rendered manifest files by resource identity and reports
field-level changes. It never modifies charm or upstream checkouts.
"""

import argparse
import hashlib
import json
from pathlib import Path

import yaml


def field_changes(before, after, path=""):
    """Describe field edits using JSON pointers without treating lists as sets."""
    if isinstance(before, dict) and isinstance(after, dict):
        changes = []
        for key in sorted(before.keys() | after.keys()):
            pointer = path + "/" + str(key).replace("~", "~0").replace("/", "~1")
            if key not in before:
                changes.append({"operation": "add", "path": pointer, "after": after[key]})
            elif key not in after:
                changes.append({"operation": "remove", "path": pointer, "before": before[key]})
            else:
                changes.extend(field_changes(before[key], after[key], pointer))
        return changes
    if isinstance(before, list) and isinstance(after, list):
        changes = []
        for index in range(max(len(before), len(after))):
            pointer = f"{path}/{index}"
            if index >= len(before):
                changes.append({"operation": "add", "path": pointer, "after": after[index]})
            elif index >= len(after):
                changes.append({"operation": "remove", "path": pointer, "before": before[index]})
            else:
                changes.extend(field_changes(before[index], after[index], pointer))
        return changes
    if type(before) is type(after) and before == after:
        return []
    return [{"operation": "replace", "path": path, "before": before, "after": after}]


def resource_inventory(text):
    """Index rendered resources without discarding duplicate identities."""
    inventory = {}
    for resource in yaml.safe_load_all(text):
        if resource is None:
            continue
        if not isinstance(resource, dict):
            raise ValueError("Expected a Kubernetes resource mapping")
        metadata = resource.get("metadata", {})
        identity = (
            resource["apiVersion"],
            resource["kind"],
            metadata.get("namespace", ""),
            metadata["name"],
        )
        if identity in inventory:
            raise ValueError(f"Duplicate resource identity: {identity}")
        inventory[identity] = resource
    return inventory


def compare_resources(old_text, new_text):
    """Compare resource contents while ignoring YAML document ordering."""
    old = resource_inventory(old_text)
    new = resource_inventory(new_text)
    changes = []
    for identity in sorted(old.keys() | new.keys()):
        if identity not in old:
            fields = [{"operation": "add", "path": "", "after": new[identity]}]
        elif identity not in new:
            fields = [{"operation": "remove", "path": "", "before": old[identity]}]
        else:
            fields = field_changes(old[identity], new[identity])
        if not fields:
            continue
        changes.append(
            {
                "identity": list(identity),
                "change": (
                    "added"
                    if identity not in old
                    else ("removed" if identity not in new else "modified")
                ),
                "before": old.get(identity),
                "after": new.get(identity),
                "fields": fields,
                "disposition": "needs-human-decision",
            }
        )
    return changes


def approval_status(changes, checks):
    """Fail closed until review and all required test categories pass."""
    required = {"lint", "unit", "integration"}
    resolved = {"apply", "already-represented", "exclude-with-reason"}
    accounted = all(
        change.get("disposition") in resolved and change.get("evidence") for change in changes
    )
    passed = all(checks.get(check) == "PASS" for check in required)
    return "ELIGIBLE_FOR_HUMAN_REVIEW" if accounted and passed else "BLOCKED"


def main():
    """Compare two rendered manifest files."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    diff = commands.add_parser("diff", help="Compare two rendered manifest files")
    diff.add_argument("old", type=Path)
    diff.add_argument("new", type=Path)
    args = parser.parse_args()
    old_bytes = args.old.read_bytes()
    new_bytes = args.new.read_bytes()
    changes = compare_resources(old_bytes.decode(), new_bytes.decode())
    print(
        json.dumps(
            {
                "schema_version": 1,
                "inputs": {
                    "old_sha256": hashlib.sha256(old_bytes).hexdigest(),
                    "new_sha256": hashlib.sha256(new_bytes).hexdigest(),
                },
                "changes": changes,
                "checks": {
                    "lint": "NOT_RUN",
                    "unit": "NOT_RUN",
                    "integration": "NOT_RUN",
                },
                "approval": approval_status(changes, {}),
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
