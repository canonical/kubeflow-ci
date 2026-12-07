"""Read-only evidence collection for upstream manifest comparisons."""

import argparse
import ast
import hashlib
import json
import subprocess
from pathlib import Path

import yaml
from jinja2 import Environment, StrictUndefined

BUILD_PATH = "manifests/kustomize/base/installs/multi-user"
CHARM_PATH = "charms/kfp-api"


def run_command(command, cwd):
    """Run a fixed argument vector, preserving failures rather than hiding them."""
    result = subprocess.run(
        command, cwd=cwd, check=False, capture_output=True, text=True, timeout=300
    )
    if result.returncode:
        raise RuntimeError(f"Command failed: {command}\n{result.stdout}\n{result.stderr}")
    return result.stdout.strip()


def local_environment(source):
    """Extract environment expressions without importing or executing the charm."""
    tree = ast.parse(source)
    methods = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef) and node.name == "_generate_environment"
    ]
    if len(methods) != 1:
        raise ValueError("Expected one _generate_environment method")
    dictionaries = [
        node.value
        for node in ast.walk(methods[0])
        if isinstance(node, ast.Assign)
        and isinstance(node.value, ast.Dict)
        and any(
            isinstance(target, ast.Name) and target.id == "env_vars" for target in node.targets
        )
    ]
    if len(dictionaries) != 1:
        raise ValueError("Expected one env_vars dictionary; manual mapping required")
    result = {}
    for key, value in zip(dictionaries[0].keys, dictionaries[0].values):
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            raise ValueError("Dynamic environment key requires manual mapping")
        if key.value in result:
            raise ValueError(f"Duplicate environment key: {key.value}")
        result[key.value] = {
            "expression": ast.unparse(value),
            "line": value.lineno,
            "literal": isinstance(value, ast.Constant),
            "value": value.value if isinstance(value, ast.Constant) else None,
        }
    return result


def upstream_environment(container, resources, namespace):
    """Expand ConfigMap-backed environment values, retaining unresolved references."""
    configmaps = {
        (item["metadata"].get("namespace", ""), item["metadata"]["name"]): item
        for item in resources
        if item["kind"] == "ConfigMap"
    }
    result = {}
    for reference in container.get("envFrom", []):
        config = reference.get("configMapRef", {})
        configmap = configmaps.get((namespace, config.get("name")))
        if configmap is None:
            raise ValueError(f"Cannot resolve envFrom reference: {reference}")
        for name, value in configmap.get("data", {}).items():
            result[reference.get("prefix", "") + name] = {"value": value}
    for variable in container.get("env", []):
        name = variable["name"]
        result[name] = {key: value for key, value in variable.items() if key != "name"}
        reference = variable.get("valueFrom", {}).get("configMapKeyRef")
        if reference:
            configmap = configmaps.get((namespace, reference["name"]))
            if configmap is not None and reference["key"] in configmap.get("data", {}):
                result[name] = {"value": configmap["data"][reference["key"]]}
    return result


def canonical_rbac(value):
    """Normalize set-like RBAC lists, without reordering workload lists."""
    if isinstance(value, dict):
        return {key: canonical_rbac(item) for key, item in value.items()}
    if isinstance(value, list):
        return sorted(
            (canonical_rbac(item) for item in value),
            key=lambda item: json.dumps(item, sort_keys=True),
        )
    return value


def image_record(name, upstream, local):
    """Propose only the exact image reference present in pinned upstream evidence."""
    reference = upstream.get("value") if isinstance(upstream, dict) else upstream
    return {
        "category": "image",
        "name": name,
        "upstream": upstream,
        "local": local,
        "target_image": reference if isinstance(reference, str) and reference else None,
        "disposition": "needs-human-decision",
        "evidence": "Pinned upstream render; image availability, entrypoint and Pebble compatibility remain unverified",
    }


def audit_api(repo, upstream, expected_commit, output):
    """Collect a deliberately partial, fail-closed API audit against pinned upstream."""
    if run_command(["git", "rev-parse", "HEAD"], upstream) != expected_commit:
        raise ValueError("Upstream HEAD does not match --upstream-commit")
    if run_command(["git", "status", "--porcelain", "--untracked-files=all"], upstream):
        raise ValueError("Upstream checkout must be clean")
    if any(output.resolve().is_relative_to(root.resolve()) for root in (repo, upstream)):
        raise ValueError("Output must be outside the target and upstream checkouts")
    if output.exists():
        raise ValueError("Output directory already exists; choose a new run directory")
    rendered = run_command(["kustomize", "build", BUILD_PATH], upstream) + "\n"
    resources = list(resource_inventory(rendered).values())
    deployments = [
        item
        for item in resources
        if item["kind"] == "Deployment" and item["metadata"]["name"] == "ml-pipeline"
    ]
    if len(deployments) != 1:
        raise ValueError("Expected one ml-pipeline deployment")
    deployment = deployments[0]
    containers = deployment["spec"]["template"]["spec"]["containers"]
    candidates = [item for item in containers if item["name"] == "ml-pipeline-api-server"]
    if len(candidates) != 1:
        raise ValueError("Expected one ml-pipeline-api-server container")
    container = candidates[0]
    environment = upstream_environment(
        container, resources, deployment["metadata"].get("namespace", "")
    )
    charm = repo / CHARM_PATH
    source = (charm / "src/charm.py").read_text()
    local = local_environment(source)
    records = []
    for name in sorted(environment.keys() | local.keys()):
        upstream_value = environment.get(name)
        local_value = local.get(name)
        equal = (
            upstream_value is not None
            and local_value is not None
            and local_value["literal"]
            and "value" in upstream_value
            and upstream_value["value"] == local_value["value"]
        )
        records.append(
            {
                "category": "environment",
                "name": name,
                "upstream": upstream_value,
                "local": local_value,
                "disposition": ("already-represented" if equal else "needs-human-decision"),
                "evidence": f"{CHARM_PATH}/src/charm.py:_generate_environment",
            }
        )
    template_path = charm / "src/templates/auth_manifests.yaml.j2"
    template = Environment(undefined=StrictUndefined).from_string(template_path.read_text())
    local_roles = {
        item["metadata"]["name"]: item
        for item in yaml.safe_load_all(template.render(app_name="audit-api", namespace="audit"))
        if item and item["kind"] == "ClusterRole"
    }
    upstream_roles = {
        item["metadata"]["name"]: item for item in resources if item["kind"] == "ClusterRole"
    }
    for name, role in local_roles.items():
        upstream_role = upstream_roles.get(name)
        projection = lambda item: canonical_rbac(
            {
                "rules": item.get("rules", []),
                "aggregationRule": item.get("aggregationRule"),
            }
        )
        equal = upstream_role is not None and projection(role) == projection(upstream_role)
        records.append(
            {
                "category": "rbac-permissions",
                "name": name,
                "upstream": projection(upstream_role) if upstream_role else None,
                "local": projection(role),
                "disposition": ("already-represented" if equal else "needs-human-decision"),
                "evidence": f"{CHARM_PATH}/src/templates/auth_manifests.yaml.j2",
            }
        )
    config = yaml.safe_load((charm / "config.yaml").read_text())["options"]
    metadata = yaml.safe_load((charm / "metadata.yaml").read_text())
    for name, upstream_value, local_value in [
        (
            "api-server",
            container["image"],
            metadata["resources"]["oci-image"]["upstream-source"],
        ),
        (
            "launcher",
            environment.get("V2_LAUNCHER_IMAGE"),
            config["launcher-image"]["default"],
        ),
        (
            "driver",
            environment.get("V2_DRIVER_IMAGE"),
            config["driver-image"]["default"],
        ),
    ]:
        records.append(image_record(name, upstream_value, local_value))
    records.append(
        {
            "category": "workload-contract",
            "name": "api-command-and-probes",
            "upstream": {
                key: container[key]
                for key in (
                    "command",
                    "args",
                    "livenessProbe",
                    "readinessProbe",
                    "startupProbe",
                )
                if key in container
            },
            "local": f"{CHARM_PATH}/src/charm.py:_kfp_api_layer and _exec_command",
            "disposition": "needs-human-decision",
            "evidence": "Kubernetes probes and Pebble checks need behavioral review",
        }
    )
    source_paths = [
        "src/charm.py",
        "config.yaml",
        "metadata.yaml",
        "src/templates/auth_manifests.yaml.j2",
    ]
    checks = dict.fromkeys(["lint", "unit", "integration"], "NOT_RUN")
    report = {
        "schema_version": 1,
        "mode": "api-comparison-audit",
        "image_policy": "upstream",
        "scope": "Partial: environment, local aggregated RBAC permissions, images, command/probes",
        "limitations": [
            "Not a complete upgrade audit or proof of runtime equivalence",
            "Other resources and RBAC labels/bindings are inventoried, not classified",
            "Dynamic Python expressions are not evaluated",
            "No registry checks, image digest resolution, source-default parsing, or test execution",
        ],
        "provenance": {
            "upstream_repository": "https://github.com/kubeflow/pipelines.git",
            "upstream_commit": expected_commit,
            "build_path": BUILD_PATH,
            "kustomize_version": run_command(["kustomize", "version"], upstream),
            "local_commit": run_command(["git", "rev-parse", "HEAD"], repo),
            "local_branch": run_command(["git", "branch", "--show-current"], repo),
            "local_status": run_command(["git", "status", "--porcelain"], repo),
            "local_files_sha256": {
                path: hashlib.sha256((charm / path).read_bytes()).hexdigest()
                for path in source_paths
            },
            "rendered_sha256": hashlib.sha256(rendered.encode()).hexdigest(),
        },
        "resource_inventory": [list(identity) for identity in resource_inventory(rendered)],
        "records": records,
        "checks": checks,
        "approval": approval_status(records, checks),
    }
    output.mkdir(parents=True)
    (output / "upstream.yaml").write_text(rendered)
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(
        json.dumps(
            {
                "report": str(output / "report.json"),
                "records": len(records),
                "unresolved": sum(
                    item["disposition"] == "needs-human-decision" for item in records
                ),
                "approval": report["approval"],
            },
            indent=2,
        )
    )
    return report


def compare_api_audits(baseline, target):
    """Identify newly changed upstream fields against one unchanged local snapshot."""
    for field in ("local_commit", "local_files_sha256"):
        if baseline["provenance"][field] != target["provenance"][field]:
            raise ValueError("Local inputs changed between baseline and target audits")
    before = {(record["category"], record["name"]): record for record in baseline["records"]}
    after = {(record["category"], record["name"]): record for record in target["records"]}
    changes = []
    for identity in sorted(before.keys() | after.keys()):
        old = before.get(identity, {})
        new = after.get(identity, {})
        if old.get("upstream") == new.get("upstream"):
            continue
        changes.append(
            {
                "category": identity[0],
                "name": identity[1],
                "before": old.get("upstream"),
                "after": new.get("upstream"),
                "local": new.get("local", old.get("local")),
                "evidence": new.get("evidence", old.get("evidence")),
                "disposition": new.get("disposition", "needs-human-decision"),
            }
        )
        if identity[0] == "image":
            changes[-1]["target_image"] = new.get("target_image")
    return changes


def upgrade_api(repo, baseline_upstream, baseline_commit, upstream, commit, output):
    """Collect baseline and target evidence without modifying the old charm."""
    if output.exists():
        raise ValueError("Output directory already exists; choose a new run directory")
    if any(
        output.resolve().is_relative_to(root.resolve())
        for root in (repo, baseline_upstream, upstream)
    ):
        raise ValueError("Output must be outside the target and upstream checkouts")
    baseline = audit_api(repo, baseline_upstream, baseline_commit, output / "baseline")
    target = audit_api(repo, upstream, commit, output / "target")
    changes = compare_api_audits(baseline, target)
    resource_changes = compare_resources(
        (output / "baseline/upstream.yaml").read_text(),
        (output / "target/upstream.yaml").read_text(),
    )
    checks = dict.fromkeys(["lint", "unit", "integration"], "NOT_RUN")
    report = {
        "schema_version": 1,
        "mode": "api-upgrade-audit",
        "image_policy": "upstream",
        "scope": "Partial KFP API mapping plus all resource deltas in the selected build",
        "limitations": target["limitations"]
        + [
            "Resource deltas remain unresolved even when an individual field matches",
            "Unchanged local/upstream differences remain in the baseline and target reports",
            "This is an evidence plan, not a patch or an approval",
        ],
        "baseline_provenance": baseline["provenance"],
        "target_provenance": target["provenance"],
        "changes": changes,
        "resource_changes": resource_changes,
        "checks": checks,
        "approval": approval_status(changes + resource_changes, checks),
    }
    (output / "report.json").write_text(json.dumps(report, indent=2) + "\n")
    (output / "summary.md").write_text(upgrade_summary(report))
    (output / "upstream-changes.md").write_text(upstream_changes_summary(report))
    print(
        json.dumps(
            {
                "report": str(output / "report.json"),
                "changed_api_fields": len(changes),
                "changed_resources": len(resource_changes),
                "approval": report["approval"],
            },
            indent=2,
        )
    )
    return report


def upgrade_summary(report):
    """Present a compact review queue without embedding full resource contents."""
    baseline = report["baseline_provenance"]
    target = report["target_provenance"]
    lines = [
        "# Upgrade Evidence Summary",
        "",
        f"Local charm commit: `{target['local_commit']}`",
        f"Upstream baseline: `{baseline['upstream_commit']}`",
        f"Upstream target: `{target['upstream_commit']}`",
        f"Build path: `{target['build_path']}`",
        "",
        "Image policy: upstream references; registry and runtime compatibility are unverified.",
        "See upstream-changes.md for upstream-only field changes and report.json for complete values.",
        "",
        f"Approval: **{report['approval']}**. This report does not approve or patch a charm.",
        "Integration tests must pass before approval. Tool unit tests are not charm validation.",
        "",
        "## Changed API Fields",
        "",
    ]
    lines.extend(
        f"- `{item['category']}/{item['name']}`: {item['disposition']}"
        for item in report["changes"]
    )
    lines.extend(["", "## Changed Resources", ""])
    lines.extend(
        f"- `{ '/'.join(item['identity']) }`: {item['change']} ({item['disposition']})"
        for item in report["resource_changes"]
    )
    lines.extend(["", "## Validation", ""])
    lines.extend(f"- {name}: {status}" for name, status in report["checks"].items())
    lines.extend(
        [
            "",
            "## Coverage And Limitations",
            "",
            "See report.json for before/after values, local expressions, evidence, and file hashes.",
            "See baseline/report.json and target/report.json for existing local/upstream differences.",
        ]
    )
    lines.extend(f"- {limitation}" for limitation in report["limitations"])
    return "\n".join(lines) + "\n"


def upstream_changes_summary(report):
    """Describe the selected upstream render delta separately from charm impact."""
    baseline = report["baseline_provenance"]
    target = report["target_provenance"]
    lines = [
        "# Upstream Manifest Changes",
        "",
        f"Baseline: `{baseline['upstream_commit']}`",
        f"Target: `{target['upstream_commit']}`",
        f"Build path: `{target['build_path']}`",
        "",
        "Scope: rendered manifests only, not a complete upstream source/release changelog.",
        "Generated names are not paired heuristically; list differences are positional.",
        "Values longer than 600 characters are shortened here; report.json retains full values.",
        "Image policy: use exact target upstream image references, not Canonical replacements.",
        "",
    ]
    for change in report["resource_changes"]:
        lines.extend(
            [
                f"## {change['change'].title()}: {' / '.join(change['identity'])}",
                "",
            ]
        )
        for field in change["fields"]:
            lines.append(f"- {field['operation']} `{field['path'] or '(resource root)'}`")
            for label in ("before", "after"):
                if label in field:
                    value = json.dumps(field[label], sort_keys=True)
                    if len(value) > 600:
                        value = value[:600] + " ... [truncated; see report.json]"
                    lines.extend([f"  {label}:", "", "```text", value, "```", ""])
    if not report["resource_changes"]:
        lines.append("No changes in the selected upstream renders.")
    return "\n".join(lines) + "\n"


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
    """Compare renders or collect an API audit without modifying charm files."""
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    diff = commands.add_parser("diff", help="Compare two rendered manifest files")
    diff.add_argument("old", type=Path)
    diff.add_argument("new", type=Path)
    api = commands.add_parser("audit-api", help="Audit kfp-api against a pinned upstream checkout")
    api.add_argument(
        "--repo", type=Path, required=True, help="External target checkout (read-only)"
    )
    api.add_argument("--upstream", type=Path, required=True)
    api.add_argument("--upstream-commit", required=True)
    api.add_argument("--output", type=Path, required=True)
    upgrade = commands.add_parser(
        "upgrade-api",
        help="Compare old/new upstream versions against an unchanged KFP API charm",
    )
    upgrade.add_argument("--repo", type=Path, required=True)
    upgrade.add_argument("--baseline-upstream", type=Path, required=True)
    upgrade.add_argument("--baseline-commit", required=True)
    upgrade.add_argument("--upstream", type=Path, required=True)
    upgrade.add_argument("--upstream-commit", required=True)
    upgrade.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.command == "upgrade-api":
        upgrade_api(
            args.repo.resolve(),
            args.baseline_upstream.resolve(),
            args.baseline_commit,
            args.upstream.resolve(),
            args.upstream_commit,
            args.output.resolve(),
        )
        return
    if args.command == "audit-api":
        audit_api(
            args.repo.resolve(),
            args.upstream.resolve(),
            args.upstream_commit,
            args.output.resolve(),
        )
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
