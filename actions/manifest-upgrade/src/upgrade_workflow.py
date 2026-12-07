"""Deterministic Git/PR guardrails and run state for manifest upgrades.

These commands never modify the target repository. They inspect Git state,
fingerprint the agreed changes, check publication preconditions and render the
draft PR body from a run-state file. Values in the state file are recorded by
the agent session and are not independently trusted CI evidence.
"""

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

import yaml

SCHEMA_VERSION = 1
JIRA_KEY = re.compile(r"[A-Z][A-Z0-9]*-[1-9][0-9]*")
COMPONENT = re.compile(r"^[a-z0-9][a-z0-9.-]*$")
VERSION = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
GITHUB_REMOTE = re.compile(
    r"^(?:git@github\.com:|ssh://git@github\.com/|https://github\.com/)"
    r"(?P<repo>[^/]+/[^/]+?)(?:\.git)?/?$"
)
PASSING_UNIT = {"PASS", "PREEXISTING_FAILURES"}
PUBLISH_OPERATIONS = {"commit", "push", "open-draft-pr"}
DRY_RUN_OPERATIONS = {"create-branch", "edit", "commit"}
PHASES = ("pre-stage", "staged", "committed", "pre-push")
GIT_ENV = {**os.environ, "GIT_OPTIONAL_LOCKS": "0", "LC_ALL": "C"}
INTEGRATION_NOTE = "- [ ] Integration tests pass in CI — required before approval"


def git(repo, *args, check=True):
    """Run a Git command without taking optional locks (no index refresh)."""
    env = GIT_ENV
    with tempfile.TemporaryDirectory() as scratch:
        if args and args[0] == "diff":
            # `git diff` may refresh and rewrite the index despite
            # GIT_OPTIONAL_LOCKS; point it at a disposable copy instead.
            git_dir = (
                subprocess.run(
                    ["git", "-C", str(repo), "rev-parse", "--absolute-git-dir"],
                    check=True,
                    capture_output=True,
                    env=GIT_ENV,
                    timeout=120,
                )
                .stdout.decode()
                .strip()
            )
            index = Path(git_dir) / "index"
            if index.exists():
                copy = Path(scratch) / "index"
                # copy2 keeps the mtime so Git still detects racily-clean entries.
                shutil.copy2(index, copy)
                env = {**GIT_ENV, "GIT_INDEX_FILE": str(copy)}
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            env=env,
            timeout=120,
        )
    if check and result.returncode:
        error = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {error}")
    return result


def out(repo, *args, check=True):
    return git(repo, *args, check=check).stdout.decode(errors="replace").strip()


def paths(repo, *args):
    """NUL-delimited path output, decoded losslessly."""
    raw = git(repo, *args).stdout
    return [item.decode("utf-8", "surrogateescape") for item in raw.split(b"\0") if item]


def issue_jira_key(issue_url):
    """Look up a GitHub issue's linked Jira ticket, if present."""
    url = urlsplit(issue_url)
    parts = url.path.strip("/").split("/")
    if (
        url.scheme != "https"
        or url.netloc != "github.com"
        or len(parts) != 4
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[0])
        or not re.fullmatch(r"[A-Za-z0-9_.-]+", parts[1])
        or parts[2] != "issues"
        or not re.fullmatch(r"[1-9][0-9]*", parts[3])
    ):
        raise ValueError(
            "Issue must be a GitHub issue URL: https://github.com/owner/repo/issues/123"
        )
    try:
        result = subprocess.run(
            [
                "gh",
                "issue",
                "view",
                parts[3],
                "--repo",
                f"{parts[0]}/{parts[1]}",
                "--json",
                "body,comments",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise RuntimeError(f"Could not look up GitHub issue: {error}") from error
    if result.returncode:
        raise RuntimeError(f"Could not look up GitHub issue: {result.stderr.strip()}")
    issue = json.loads(result.stdout)
    texts = [issue["body"] or ""] + [comment["body"] or "" for comment in issue["comments"]]
    # Only Jira links establish a connection; unrelated ticket mentions do not.
    keys = {
        key
        for text in texts
        for key in re.findall(
            r"https?://[^\s<>()\"']+/browse/([A-Z][A-Z0-9]*-[1-9][0-9]*)(?![A-Z0-9])",
            text,
        )
    }
    if len(keys) > 1:
        raise ValueError(
            f"Multiple linked Jira tickets found: {', '.join(sorted(keys))}; specify --jira"
        )
    return next(iter(keys), None)


def branch_name(jira_key, component, old_version, new_version):
    """Return a Jira-prefixed upgrade branch, or a feat-prefixed branch."""
    if jira_key is not None and not JIRA_KEY.fullmatch(jira_key):
        raise ValueError(f"Jira key must look like PROJECT-123, got {jira_key!r}")
    slug = re.sub(r"[\s_/]+", "-", component.strip().lower())
    if not COMPONENT.match(slug):
        raise ValueError(f"Invalid component name {component!r}")
    for version in (old_version, new_version):
        if not VERSION.match(version):
            raise ValueError(f"Invalid version {version!r}")
    return f"{jira_key or 'feat'}-upgrade-{slug}-{old_version}-to-{new_version}"


def github_repo(url):
    """Return owner/repo for a GitHub remote URL, or None."""
    match = GITHUB_REMOTE.match(url.strip())
    return match.group("repo") if match else None


def remotes(repo):
    """Every push URL per remote; github is set only if all URLs agree."""
    result = {}
    for name in out(repo, "remote").splitlines():
        urls = out(repo, "remote", "get-url", "--push", "--all", name).splitlines()
        repos = {github_repo(url) for url in urls}
        single = repos.pop() if len(repos) == 1 else None
        result[name] = {"push_urls": urls, "github": single}
    return result


def worktree_status(repo, base_commit=None):
    """Committed (base..HEAD), staged, unstaged and untracked paths."""
    diff = ("diff", "--name-only", "-z", "--no-renames")
    head = resolve_commit(repo, "HEAD")
    staged = paths(repo, *diff, "--cached") if head else []
    return {
        "committed": (paths(repo, *diff, base_commit, "HEAD") if base_commit and head else []),
        "staged": staged,
        "unstaged": paths(repo, *diff),
        "untracked": paths(repo, "ls-files", "-z", "--others", "--exclude-standard"),
    }


def resolve_commit(repo, ref):
    result = git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}", check=False)
    return result.stdout.decode().strip() or None


def preflight(repo, base, branch, remote):
    """Inspect the target before branch creation; never changes the repository."""
    root = Path(out(repo, "rev-parse", "--show-toplevel"))
    current = out(root, "branch", "--show-current") or None
    status = worktree_status(root)
    del status["committed"]
    base_commit = resolve_commit(root, base) or resolve_commit(root, f"{remote}/{base}")
    local = resolve_commit(root, f"refs/heads/{branch}")
    tracked = resolve_commit(root, f"refs/remotes/{remote}/{branch}")
    remote_info = remotes(root)
    blocked, decisions = [], []
    if status["staged"]:
        blocked.append("The index has staged changes; resolve them before starting.")
    if status["unstaged"] or status["untracked"]:
        decisions.append("Uncommitted changes exist and would be carried onto the upgrade branch.")
    if not base_commit:
        blocked.append(f"Base {base!r} does not resolve locally or as {remote}/{base}.")
    if remote not in remote_info:
        blocked.append(f"Push remote {remote!r} is not configured.")
    elif not remote_info[remote]["github"]:
        blocked.append(f"Push remote {remote!r} does not push to exactly one GitHub repository.")
    extra = []
    existing = local or tracked
    if existing and base_commit:
        extra = out(root, "log", "--oneline", f"{base_commit}..{existing}")
        extra = extra.splitlines()
        if extra:
            decisions.append(
                f"Branch {branch!r} already has {len(extra)} commit(s) not in the "
                "base; confirm they belong to this upgrade."
            )
    return {
        "status": "BLOCKED" if blocked else "NEEDS_DECISION" if decisions else "OK",
        "blocked": blocked,
        "decisions": decisions,
        "repo": str(root),
        "current_branch": current,
        "head": resolve_commit(root, "HEAD"),
        "base": {"ref": base, "commit": base_commit},
        "branch": {
            "name": branch,
            "local_commit": local,
            "remote_tracking_commit": tracked,
            "commits_not_in_base": extra,
            "action": "use-existing" if existing else "create",
        },
        "remotes": remote_info,
        "worktree": status,
        "note": "Remote-tracking refs are as last fetched; this command does not fetch.",
    }


def new_state(
    repo,
    jira_key,
    component,
    old_version,
    new_version,
    base,
    remote,
    commit_message=None,
    pr_title=None,
    issue_url=None,
):
    """Create the initial run state, binding branch, base and remotes.

    The commit message and PR title default to the skill's convention; pass
    values derived from the repository's history when it uses another format.
    """
    name = branch_name(jira_key, component, old_version, new_version)
    checked = preflight(repo, base, name, remote)
    if not checked["base"]["commit"]:
        raise ValueError(f"Base {base!r} does not resolve in {repo}.")
    remote_info = checked["remotes"].get(remote, {})
    upstream_remote = checked["remotes"].get("upstream", {})
    return {
        "schema_version": SCHEMA_VERSION,
        "jira_key": jira_key,
        "issue_url": issue_url,
        "component": component,
        "old_version": old_version,
        "new_version": new_version,
        "repo": checked["repo"],
        "base": checked["base"],
        "branch": name,
        "push": {"remote": remote, "head_repo": remote_info.get("github")},
        "pr": {
            "repo": upstream_remote.get("github") or remote_info.get("github"),
            "base": base,
            "title": pr_title
            or f"{f'{jira_key}: ' if jira_key else ''}Upgrade {component} {old_version} to {new_version}",
            "url": None,
        },
        "commit_message": commit_message or f"feat: upgrade {component} to {new_version}",
        "charms": [],
        "upstream": {"old": {}, "new": {}, "build_paths": [], "adapter": None},
        "authorization": {"granted": False},
        "allowlist": [],
        "preexisting_changes": [],
        "summary": "",
        "decisions": [],
        "changes": [],
        "not_applied": [],
        "reviewer_attention": [],
        "validation": {
            "fingerprint": None,
            "commands": [],
            "lint": "NOT_RUN",
            "unit": "NOT_RUN",
            "integration_collection": "NOT_RUN",
            "integration": "NOT_RUN",
            "integration_variants": [],
            "preexisting_failures_acknowledged": False,
        },
        "review": {"rounds": [], "publish_with_open_findings": False},
        "user_confirmed": False,
        "manifest_diff": {"files": [], "url": None},
        "release_notes": [],
        "shared_resources": [],
        "release": {},
        "manual_checks": [],
        "release_notes_url": None,
        "ci": {"checks": []},
        "preflight": checked,
    }


def allowed(path, allowlist):
    return any(
        path == entry or (entry.endswith("/") and path.startswith(entry)) for entry in allowlist
    )


def entry_record(repo, path):
    """Type-tagged working-tree record: mode, symlink target, gitlink or delete."""
    full = Path(repo) / path
    if full.is_symlink():
        return [path, "symlink", os.readlink(full)]
    if full.is_dir():
        commit = resolve_commit(full, "HEAD") if (full / ".git").exists() else None
        return [path, "gitlink" if commit else "directory", commit]
    if full.is_file():
        mode = "100755" if os.access(full, os.X_OK) else "100644"
        return [path, mode, hashlib.sha256(full.read_bytes()).hexdigest()]
    return [path, "deleted", None]


def fingerprint(repo, base_commit, allowlist):
    """Hash the base commit plus records of allowlisted paths changed from it."""
    status = worktree_status(repo, base_commit)
    net = paths(repo, "diff", "--name-only", "-z", "--no-renames", base_commit)
    changed = set(net) | set(status["committed"]) | set(status["untracked"])
    records = [entry_record(repo, path) for path in sorted(changed) if allowed(path, allowlist)]
    payload = json.dumps([base_commit, records], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8", "surrogateescape")).hexdigest()


def preexisting_records(repo, preexisting):
    return [entry_record(repo, path) for path in sorted(preexisting)]


def authorization_snapshot(state):
    """The publication details the user authorized; compared at publish time."""
    remote = remotes(state["repo"]).get(state["push"]["remote"], {})
    return {
        "repo": state["repo"],
        "pr_title": state["pr"]["title"],
        "branch": state["branch"],
        "base_commit": state["base"]["commit"],
        "push_remote": state["push"]["remote"],
        "push_urls": remote.get("push_urls", []),
        "head_repo": state["push"]["head_repo"],
        "pr_repo": state["pr"]["repo"],
        "pr_base": state["pr"]["base"],
        "commit_message": state["commit_message"],
        "preexisting": preexisting_records(state["repo"], state["preexisting_changes"]),
    }


def authorize(state, operations, dry_run=False):
    """Record the user's single Git/PR authorization with a destination snapshot.

    A dry run may only create the branch, edit and commit locally; push, gist
    and PR creation are rejected.
    """
    operations = set(operations)
    if dry_run:
        extra = operations - DRY_RUN_OPERATIONS
        if extra:
            raise ValueError(f"A dry run cannot authorize {sorted(extra)}.")
        if "commit" not in operations:
            raise ValueError("A dry run must include commit.")
    else:
        missing = PUBLISH_OPERATIONS - operations
        if missing:
            raise ValueError(f"Authorization must include {sorted(missing)}.")
    state["authorization"] = {
        "granted": True,
        "dry_run": dry_run,
        "operations": sorted(operations),
        "snapshot": authorization_snapshot(state),
    }
    return state


def open_findings(state):
    rounds = state["review"]["rounds"]
    if not rounds:
        return []
    return [
        finding
        for finding in rounds[-1].get("findings", [])
        if finding.get("status", "open") != "resolved"
    ]


def is_dry_run(state):
    """Dry run if authorized as one, or flagged by a legacy top-level key."""
    return bool(state["authorization"].get("dry_run") or state.get("dry_run"))


def check_authorization(state, reasons):
    auth = state["authorization"]
    if not auth.get("granted"):
        reasons.append("Git/PR authorization has not been recorded.")
        return
    required = {"commit"} if is_dry_run(state) else PUBLISH_OPERATIONS
    if required - set(auth.get("operations", [])):
        reasons.append(f"Authorization does not cover {sorted(required)}.")
    snapshot = auth.get("snapshot") or {}
    current = authorization_snapshot(state)
    changed = sorted(key for key in current if snapshot.get(key) != current[key])
    if changed:
        reasons.append(f"Authorized details changed since approval: {changed}")


def check_paths(state, status, phase, reasons):
    allowlist, preexisting = state["allowlist"], set(state["preexisting_changes"])
    overlap = sorted(path for path in preexisting if allowed(path, allowlist))
    if overlap:
        reasons.append(f"Pre-existing changes overlap the allowlist: {overlap}")
    committed = [p for p in status["committed"] if not allowed(p, allowlist)]
    if committed:
        reasons.append(f"Committed paths outside the allowlist: {committed}")
    staged_outside = [p for p in status["staged"] if not allowed(p, allowlist)]
    if staged_outside:
        reasons.append(f"Staged paths outside the allowlist: {staged_outside}")
    local = status["unstaged"] + status["untracked"]
    outside = sorted({p for p in local if not allowed(p, allowlist) and p not in preexisting})
    if outside:
        reasons.append(f"Changed paths outside the allowlist: {outside}")
    pending = sorted({p for p in local if allowed(p, allowlist)})
    if phase == "pre-stage" and status["staged"]:
        reasons.append(f"The index is not empty: {status['staged']}")
    if phase == "staged":
        if not status["staged"]:
            reasons.append("Nothing is staged.")
        if pending:
            reasons.append(f"Allowlisted paths are not fully staged: {pending}")
    if phase == "pre-push":
        gist = "create-gist" in state["authorization"].get("operations", [])
        if gist and not state.get("manifest_diff", {}).get("files"):
            reasons.append("Run manifest-diff before uploading the gist.")
        elif gist and not state.get("manifest_diff", {}).get("url"):
            reasons.append(
                "Upload the manifest diff gist, record manifest_diff.url and "
                "re-render the PR body."
            )
    if phase in {"committed", "pre-push"}:
        if status["staged"]:
            reasons.append(f"Uncommitted staged paths: {status['staged']}")
        if pending:
            reasons.append(f"Allowlisted changes are not committed: {pending}")
        subject = out(state["repo"], "log", "-1", "--format=%s")
        if subject != state["commit_message"]:
            reasons.append(
                f"HEAD commit message {subject!r} is not the authorized "
                f"{state['commit_message']!r}."
            )


def check_validation(state, current_print, reasons):
    validation = state["validation"]
    if validation["fingerprint"] != current_print:
        reasons.append("The current diff differs from the last validated diff.")
    unit = validation["unit"]
    if unit not in PASSING_UNIT:
        reasons.append(f"Unit tests are {unit}, not PASS.")
    if unit == "PREEXISTING_FAILURES" and not validation["preexisting_failures_acknowledged"]:
        reasons.append("Pre-existing unit failures have not been acknowledged.")
    if validation["integration_collection"] != "PASS":
        reasons.append(f"Integration collection is {validation['integration_collection']}.")
    if validation["lint"] not in {"PASS", "NOT_APPLICABLE"}:
        reasons.append(f"Lint is {validation['lint']}, not PASS.")
    rounds = state["review"]["rounds"]
    override = state["review"]["publish_with_open_findings"]
    if not rounds:
        if not override:
            reasons.append("No independent review has been recorded.")
    else:
        last = rounds[-1]
        if last.get("fingerprint") != current_print:
            reasons.append("The last review does not cover the current diff.")
        if last.get("status") != "PASS" and not override:
            reasons.append(f"The last review status is {last.get('status')}.")


def publish_check(state, phase="pre-stage"):
    """Fail closed unless the repository matches the validated, reviewed patch.

    Phases: ``pre-stage`` before ``git add``, ``staged`` before ``git commit``,
    ``committed`` before ``git push`` (catches hooks that changed the commit).
    """
    if phase not in PHASES:
        raise ValueError(f"Unknown phase {phase!r}")
    reasons = []
    repo, base_commit = state["repo"], state["base"].get("commit")
    result = {"status": "BLOCKED", "reasons": reasons, "phase": phase}
    if not base_commit or not resolve_commit(repo, base_commit):
        reasons.append("The recorded base commit does not resolve.")
        return result
    expected = branch_name(
        state["jira_key"],
        state["component"],
        state["old_version"],
        state["new_version"],
    )
    if state["branch"] != expected:
        reasons.append(f"Branch {state['branch']!r} does not match {expected!r}.")
    if not state["allowlist"]:
        reasons.append("The file allowlist is empty.")
    if not (state["push"]["remote"] and state["push"]["head_repo"]):
        reasons.append("Push remote or head repository is missing.")
    if not (state["pr"]["repo"] and state["pr"]["base"]):
        reasons.append("PR base repository or branch is missing.")
    check_authorization(state, reasons)
    current = out(repo, "branch", "--show-current")
    if current != state["branch"]:
        reasons.append(f"Current branch is {current!r}, not {state['branch']!r}.")
    ancestor = git(repo, "merge-base", "--is-ancestor", base_commit, "HEAD", check=False)
    if ancestor.returncode:
        reasons.append("The recorded base commit is not an ancestor of HEAD.")
    status = worktree_status(repo, base_commit)
    check_paths(state, status, phase, reasons)
    current_print = fingerprint(repo, base_commit, state["allowlist"])
    check_validation(state, current_print, reasons)
    if not state["user_confirmed"]:
        reasons.append("The user has not confirmed the final summary.")
    if not state.get("release_notes"):
        reasons.append(
            "Record upstream release-note summaries, or an entry stating they " "are unavailable."
        )
    ready = "READY"
    if phase in {"committed", "pre-push"} and is_dry_run(state):
        ready = "DRY_RUN"
    result.update(
        status="BLOCKED" if reasons else ready,
        fingerprint=current_print,
        worktree=status,
    )
    if result["status"] == "DRY_RUN":
        result["note"] = "Dry run complete: do not push, create a gist or open a PR."
    return result


def bullet_list(items, empty="None."):
    return "\n".join(f"- {item}" for item in items) if items else empty


def summary_refs(state):
    refs = []
    issue = state.get("issue_url")
    if issue:
        number = issue.rstrip("/").rsplit("/", 1)[-1]
        refs.append(f"Closes #{number}" if state.get("closes_issue", True) else issue)
    if state.get("jira_key"):
        refs.append(state["jira_key"])
    return " · ".join(refs)


def attention_items(state):
    items = [
        f"**Must release together:** {item['owner']} also ships {item['resource']}"
        + (f" ({item['note']})" if item.get("note") else "")
        for item in state.get("shared_resources", [])
    ]
    release = state.get("release") or {}
    if release.get("plan"):
        backport = f" Backport: {release['backport']}." if release.get("backport") else ""
        items.append(f"**Release:** {release['plan']}{backport}")
    items += list(state["reviewer_attention"])
    items += [
        f"**Not applied:** {item['delta']} ({item['reason']})"
        for item in state["not_applied"]
        if item.get("behavioral")
    ]
    items += [f"**Open review finding:** {item['summary']}" for item in open_findings(state)]
    return items


def testing_items(state):
    validation = state["validation"]
    unit = "Lint and unit tests"
    if validation["unit"] == "PREEXISTING_FAILURES":
        unit += " (unit failures also present on the base branch, pre-existing)"
    variants = validation.get("integration_variants") or []
    collect = "Integration tests collect" + (f" ({', '.join(variants)})" if variants else "")
    lines = [
        f"- [{'x' if validation['lint'] in {'PASS', 'NOT_APPLICABLE'} and validation['unit'] in PASSING_UNIT else ' '}] {unit}",
        f"- [{'x' if validation['integration_collection'] == 'PASS' else ' '}] {collect}",
    ]
    lines += [f"- [x] {check}" for check in state.get("manual_checks", [])]
    lines.append(INTEGRATION_NOTE)
    return "\n".join(lines)


def pr_body(state):
    """Render the fixed four-section PR template from recorded run state."""
    if not state["summary"] or not state["changes"]:
        raise ValueError("State needs a summary and at least one change to render.")
    summary = [state["summary"]]
    refs = summary_refs(state)
    if refs:
        summary.append(refs)
    links = []
    gist_url = state.get("manifest_diff", {}).get("url")
    if gist_url:
        links.append(f"[manifest diff]({gist_url})")
    elif "create-gist" in state["authorization"].get("operations", []):
        links.append("manifest diff: link added at publication")
    if state.get("release_notes_url"):
        links.append(f"[release notes]({state['release_notes_url']})")
    upstream = f"Upstream: {state['old_version']} → {state['new_version']}"
    if links:
        upstream += f" ({' · '.join(links)})"
    summary.append(upstream)

    sections = [
        ("Summary", "\n".join(summary)),
        ("Changes", bullet_list([c["summary"] for c in state["changes"]])),
        ("Needs reviewer attention", bullet_list(attention_items(state))),
        ("Testing", testing_items(state)),
    ]
    return "\n\n".join(f"## {title}\n{body}" for title, body in sections) + "\n"


def manifest_documents(text):
    """Parsed resources sorted by identity, so document order does not matter."""
    documents = [doc for doc in yaml.safe_load_all(text) if doc]

    def identity(doc):
        metadata = doc.get("metadata") or {}
        return (
            doc.get("kind", ""),
            metadata.get("namespace") or "",
            metadata.get("name", ""),
            doc.get("apiVersion", ""),
        )

    return sorted(documents, key=identity)


def manifest_diffs(old_text, new_text, old_label, new_label):
    """Unified diffs of rendered manifests, split into CRDs and other resources.

    Returns only non-empty diffs, keyed ``crds`` and ``resources``.
    """
    groups = {"crds": ([], []), "resources": ([], [])}
    for side, text in enumerate((old_text, new_text)):
        for doc in manifest_documents(text):
            key = "crds" if doc.get("kind") == "CustomResourceDefinition" else "resources"
            groups[key][side].append(doc)
    diffs = {}
    for key, (old_docs, new_docs) in groups.items():
        old_yaml, new_yaml = (
            (yaml.safe_dump_all(docs, sort_keys=False, explicit_start=True) if docs else "")
            for docs in (old_docs, new_docs)
        )
        diff = "".join(
            difflib.unified_diff(
                old_yaml.splitlines(keepends=True),
                new_yaml.splitlines(keepends=True),
                fromfile=old_label,
                tofile=new_label,
            )
        )
        if diff:
            diffs[key] = diff
    return diffs


def write_manifest_diffs(state, state_path, old_path, new_path, labels=None):
    """Write the split diffs next to the state file and record them in state."""
    old_label, new_label = labels or (
        f"{state['component']} {state['old_version']}",
        f"{state['component']} {state['new_version']}",
    )
    diffs = manifest_diffs(
        Path(old_path).read_text(), Path(new_path).read_text(), old_label, new_label
    )
    slug = re.sub(r"[\s_/]+", "-", state["component"].strip().lower())
    stem = f"{slug}-{state['old_version']}-to-{state['new_version']}"
    run_dir = Path(state_path).resolve().parent
    files = []
    for key in ("crds", "resources"):
        target = run_dir / f"{stem}-{key}.diff"
        if key in diffs:
            target.write_text(diffs[key])
            files.append(str(target))
        elif target.exists():
            target.unlink()
    state["manifest_diff"] = {"files": files, "url": None}
    return files


def load_state(path):
    state = json.loads(Path(path).read_text())
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ValueError(f"Unsupported state schema in {path}")
    return state


def write_new(path, text):
    """Write a file, refusing to overwrite existing output."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x") as handle:
        handle.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    name = commands.add_parser("branch-name", help="Print the upgrade branch name")
    identifiers = name.add_mutually_exclusive_group()
    identifiers.add_argument("--jira")
    identifiers.add_argument("--issue", help="GitHub issue URL; look up a linked Jira ticket")
    for flag in ("--component", "--old", "--new"):
        name.add_argument(flag, required=True)

    check = commands.add_parser("preflight", help="Inspect target Git state")
    check.add_argument("--repo", type=Path, required=True)
    check.add_argument("--base", required=True)
    check.add_argument("--branch", required=True)
    check.add_argument("--remote", default="origin")

    init = commands.add_parser("init-run", help="Create runs/<run>/state.json")
    init.add_argument("--run-dir", type=Path, required=True)
    init.add_argument("--repo", type=Path, required=True)
    identifiers = init.add_mutually_exclusive_group()
    identifiers.add_argument("--jira")
    identifiers.add_argument("--issue", help="GitHub issue URL; look up a linked Jira ticket")
    init.add_argument("--component", required=True)
    init.add_argument("--old", required=True)
    init.add_argument("--new", required=True)
    init.add_argument("--base", required=True)
    init.add_argument("--remote", default="origin")
    init.add_argument("--commit-message", help="Default: feat: upgrade <c> to <new>")
    init.add_argument("--pr-title", help="Default: <JIRA>: Upgrade <c> <old> to <new>")

    for command in (
        "fingerprint",
        "authorize",
        "publish-check",
        "pr-body",
        "manifest-diff",
    ):
        sub = commands.add_parser(command)
        sub.add_argument("--state", type=Path, required=True)
        if command == "authorize":
            sub.add_argument("--operations", nargs="+", required=True)
            sub.add_argument("--dry-run", action="store_true")
        if command == "publish-check":
            sub.add_argument("--phase", choices=PHASES, default="pre-stage")
        if command == "pr-body":
            sub.add_argument("--output", type=Path)
        if command == "manifest-diff":
            sub.add_argument("--old", type=Path, required=True, help="Old render")
            sub.add_argument("--new", type=Path, required=True, help="New render")
            sub.add_argument("--old-label")
            sub.add_argument("--new-label")

    args = parser.parse_args(argv)
    if args.command == "branch-name":
        jira_key = issue_jira_key(args.issue) if args.issue else args.jira
        print(branch_name(jira_key, args.component, args.old, args.new))
        return 0
    if args.command == "preflight":
        result = preflight(args.repo, args.base, args.branch, args.remote)
        print(json.dumps(result, indent=2))
        return 1 if result["status"] == "BLOCKED" else 0
    if args.command == "init-run":
        jira_key = issue_jira_key(args.issue) if args.issue else args.jira
        state = new_state(
            args.repo,
            jira_key,
            args.component,
            args.old,
            args.new,
            args.base,
            args.remote,
            args.commit_message,
            args.pr_title,
            args.issue,
        )
        target = args.run_dir.resolve() / "state.json"
        if Path(state["repo"]) in target.parents:
            raise ValueError("The run directory must be outside the target repository.")
        write_new(target, json.dumps(state, indent=2) + "\n")
        print(target)
        return 0
    state = load_state(args.state)
    if args.command == "fingerprint":
        print(fingerprint(state["repo"], state["base"]["commit"], state["allowlist"]))
        return 0
    if args.command == "authorize":
        authorize(state, args.operations, dry_run=args.dry_run)
        args.state.write_text(json.dumps(state, indent=2) + "\n")
        print(json.dumps(state["authorization"], indent=2))
        return 0
    if args.command == "publish-check":
        result = publish_check(state, phase=args.phase)
        print(json.dumps(result, indent=2))
        return 0 if result["status"] == "READY" else 1
    if args.command == "manifest-diff":
        labels = None
        if args.old_label or args.new_label:
            labels = (args.old_label or str(args.old), args.new_label or str(args.new))
        files = write_manifest_diffs(state, args.state, args.old, args.new, labels)
        args.state.write_text(json.dumps(state, indent=2) + "\n")
        print("\n".join(files) or "No manifest changes.")
        return 0
    body = pr_body(state)
    if args.output:
        if args.output.resolve().parent == args.state.resolve().parent:
            args.output.write_text(body)
        else:
            write_new(args.output, body)
        print(args.output)
    else:
        sys.stdout.write(body)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (FileExistsError, KeyError, RuntimeError, ValueError) as error:
        print(f"error: {error}", file=sys.stderr)
        sys.exit(2)
