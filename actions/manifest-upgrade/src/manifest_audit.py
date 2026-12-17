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


SIDES = ("old_upstream", "new_upstream", "old_charm", "final_charm")
COMPARISONS = {
    "upstream_change": ("old_upstream", "new_upstream"),
    "charm_change": ("old_charm", "final_charm"),
    "final_discrepancy": ("final_charm", "new_upstream"),
}
RBAC_KINDS = {"Role", "ClusterRole"}
RBAC_LIST_FIELDS = {
    "apiGroups",
    "resources",
    "verbs",
    "resourceNames",
    "nonResourceURLs",
}


def _identity(value):
    if (
        not isinstance(value, list)
        or len(value) != 4
        or any(not isinstance(part, str) for part in value)
        or not all(value[index] for index in (0, 1, 3))
    ):
        raise ValueError("Resource identity must be [apiVersion, kind, namespace, name]")
    return tuple(value)


def _mapping_entries(document):
    if not isinstance(document, dict) or set(document) != {"mappings"}:
        raise ValueError("Mapping document must contain only a mappings list")
    mappings = document["mappings"]
    if not isinstance(mappings, list):
        raise ValueError("mappings must be a list")
    ids = set()
    parsed = []
    for entry in mappings:
        if not isinstance(entry, dict) or set(entry) - {
            "id",
            "evidence",
            "implementation",
            *SIDES,
        }:
            raise ValueError("Invalid mapping entry or unknown mapping field")
        name = entry.get("id")
        evidence = entry.get("evidence")
        if not isinstance(name, str) or not name.strip() or name in ids:
            raise ValueError("Mapping ids must be unique nonempty strings")
        if (
            not isinstance(evidence, list)
            or not evidence
            or any(not isinstance(item, str) or not item.strip() for item in evidence)
        ):
            raise ValueError(f"Mapping {name}: evidence must be a nonempty string list")
        implementation = entry.get("implementation", [])
        if not isinstance(implementation, list) or any(
            not isinstance(item, str) or not item.strip() for item in implementation
        ):
            raise ValueError(f"Mapping {name}: implementation must be a string list")
        item = {"id": name, "evidence": evidence, "implementation": implementation}
        ids.add(name)
        for side in SIDES:
            identities = entry.get(side)
            if not isinstance(identities, list):
                raise ValueError(f"Mapping {name}: {side} must be a list")
            item[side] = [_identity(identity) for identity in identities]
            if len(set(item[side])) != len(item[side]):
                raise ValueError(f"Mapping {name}: duplicate identity in {side}")
        parsed.append(item)
    return parsed


def _rbac_rules(resource):
    rules = resource.get("rules", [])
    if not isinstance(rules, list):
        raise ValueError("RBAC rules must be a list")
    normalized = {}
    for rule in rules:
        if not isinstance(rule, dict):
            raise ValueError("RBAC rules must contain mappings")
        rule = dict(rule)
        for key in RBAC_LIST_FIELDS & rule.keys():
            value = rule[key]
            if not isinstance(value, list) or any(not isinstance(part, str) for part in value):
                raise ValueError(f"RBAC {key} must be a list of strings")
            rule[key] = sorted(set(value))
        normalized[json.dumps(rule, sort_keys=True)] = rule
    return normalized


def _rbac_difference(before, after):
    old_rules = _rbac_rules(before)
    new_rules = _rbac_rules(after)
    return {
        "removed_rules": [old_rules[key] for key in sorted(old_rules.keys() - new_rules.keys())],
        "added_rules": [new_rules[key] for key in sorted(new_rules.keys() - old_rules.keys())],
    }


def reconcile(inputs, mapping_document):
    """Produce evidence for explicit mappings, without deciding equivalence."""
    if set(inputs) != set(SIDES):
        raise ValueError("All four manifest inputs are required")
    inventories = {side: resource_inventory(inputs[side]) for side in SIDES}
    mappings = _mapping_entries(mapping_document)
    owners = {side: {} for side in SIDES}
    for mapping in mappings:
        for side in SIDES:
            for identity in mapping[side]:
                owners[side].setdefault(identity, []).append(mapping["id"])

    gaps = []
    for side in SIDES:
        if not inventories[side]:
            gaps.append({"type": "empty_inventory", "side": side})
        for identity in sorted(inventories[side].keys() - owners[side].keys()):
            gaps.append({"type": "unmapped", "side": side, "identity": list(identity)})
        for identity, names in sorted(owners[side].items()):
            if len(names) > 1:
                gaps.append(
                    {
                        "type": "ambiguous",
                        "side": side,
                        "identity": list(identity),
                        "mappings": names,
                    }
                )
            if identity not in inventories[side]:
                gaps.append(
                    {
                        "type": "missing",
                        "side": side,
                        "identity": list(identity),
                        "mappings": names,
                    }
                )

    results = []
    for mapping in mappings:
        result = {
            "id": mapping["id"],
            "evidence": mapping["evidence"],
            "implementation": mapping["implementation"],
            "resources": {side: [list(identity) for identity in mapping[side]] for side in SIDES},
            "comparisons": {},
        }
        for comparison, (left, right) in COMPARISONS.items():
            left_ids, right_ids = mapping[left], mapping[right]
            if len(left_ids) != 1 or len(right_ids) != 1:
                gaps.append(
                    {
                        "type": "not_one_to_one",
                        "mapping": mapping["id"],
                        "comparison": comparison,
                        "counts": {left: len(left_ids), right: len(right_ids)},
                    }
                )
                continue
            left_id, right_id = left_ids[0], right_ids[0]
            if (
                left_id not in inventories[left]
                or right_id not in inventories[right]
                or len(owners[left][left_id]) != 1
                or len(owners[right][right_id]) != 1
            ):
                continue
            before, after = inventories[left][left_id], inventories[right][right_id]
            compared = {
                "fields": field_changes(before, after),
                "disposition": "unresolved",
            }
            if before["kind"] in RBAC_KINDS and after["kind"] in RBAC_KINDS:
                compared["rbac"] = _rbac_difference(before, after)
            result["comparisons"][comparison] = compared
        results.append(result)
    return {
        "schema_version": 1,
        "inputs": {side: hashlib.sha256(inputs[side].encode()).hexdigest() for side in SIDES},
        "raw_diffs": {
            name: compare_resources(inputs[left], inputs[right])
            for name, (left, right) in COMPARISONS.items()
        },
        "mappings": results,
        "coverage_gaps": gaps,
    }


def main():
    """Compare two rendered manifest files."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    diff = commands.add_parser("diff", help="Compare two rendered manifest files")
    diff.add_argument("old", type=Path)
    diff.add_argument("new", type=Path)
    report = commands.add_parser("reconcile", help="Compare explicitly mapped resources")
    for side in SIDES:
        report.add_argument("--" + side.replace("_", "-"), type=Path, required=True)
    report.add_argument("--mappings", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "reconcile":
        inputs = {side: getattr(args, side).read_bytes().decode("utf-8") for side in SIDES}
        mappings = yaml.safe_load(args.mappings.read_text())
        print(json.dumps(reconcile(inputs, mappings), indent=2))
        return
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
