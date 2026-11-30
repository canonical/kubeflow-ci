# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""Command-line entrypoint for the bump-rock workflow.

Each pipeline stage (parse, validate-urls, fetch, generate, run,
open-pr) is exposed as a sub-command so that it can be exercised
independently while developing locally, without burning LLM tokens or
touching GitHub. The CLI is rock-agnostic: it works for any rock folder
in any canonical/*-rocks repository that follows the conventional
`# Based on <github-url>` + tox `pack` / `sanity` layout.

Examples:
    bump-rock parse <rock-folder>
    bump-rock validate-urls <rock-folder> --target-version vX.Y.Z
    bump-rock fetch <rock-folder> --target-version vX.Y.Z --out tmp/
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import subprocess
import sys
from dataclasses import asdict
from pathlib import Path
from typing import List, Tuple

import requests

from . import fetch as fetch_mod
from . import generate as generate_mod
from . import git_ops as git_ops_mod
from . import llm as llm_mod
from . import pr as pr_mod
from . import repair as repair_mod
from . import resolve as resolve_mod
from . import rockcraft
from . import run as run_mod
from .errors import BumpRockError
from .urls import UpstreamRef, parse_all


def _github_token_from_env() -> str | None:
    """Return a GitHub token from the environment for API authentication."""
    return os.environ.get("GITHUB_TOKEN") or os.environ.get("ROCKS_REPO_TOKEN")


def _github_workflow_run_url() -> str | None:
    """Return the canonical URL of the current GitHub Actions run, if any.

    Built from the standard `GITHUB_SERVER_URL`, `GITHUB_REPOSITORY`, and
    `GITHUB_RUN_ID` env vars that the runner sets for every Actions job.
    Returns `None` outside of Actions (so local invocations don't add a
    bogus link to the PR body).
    """
    server = os.environ.get("GITHUB_SERVER_URL")
    repo = os.environ.get("GITHUB_REPOSITORY")
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not (server and repo and run_id):
        return None
    return f"{server}/{repo}/actions/runs/{run_id}"


ROCK_AGENTS_FILE = "AGENTS.md"


def _context_arg(value: str) -> str:
    """argparse type for `--context`: inline text, `@path` for a file, `@@` for a literal `@`."""
    if value.startswith("@@"):
        return value[1:]
    if not value.startswith("@"):
        return value
    path = Path(value[1:]).expanduser()
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError) as exc:
        raise argparse.ArgumentTypeError(f"cannot read context file {path}: {exc}") from exc


def _rock_context(rock_dir: Path, extra: str | None) -> str:
    """Combine the rock's AGENTS.md (if present) with the `--context` text."""
    parts = []
    agents = rock_dir / ROCK_AGENTS_FILE
    if agents.is_file():
        parts.append(
            f"--- {ROCK_AGENTS_FILE} in the rock folder ---\n{agents.read_text().strip()}"
        )
    if extra and extra.strip():
        parts.append(f"--- notes for this run ---\n{extra.strip()}")
    return "\n\n".join(parts)


def _print_json(payload) -> None:
    print(json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False))


def _int_at_least(minimum: int):
    """Return an argparse `type` that parses an int and rejects values below `minimum`."""

    def parse_int(value: str) -> int:
        number = int(value)
        if number < minimum:
            raise argparse.ArgumentTypeError(f"must be >= {minimum}, got {number}")
        return number

    return parse_int


def _branch_name(value: str) -> str:
    """argparse type for `--branch`: a valid git branch name other than `main`."""
    check = subprocess.run(
        ["git", "check-ref-format", "--branch", value], capture_output=True, text=True
    )
    if check.returncode != 0 or value.startswith("-"):
        raise argparse.ArgumentTypeError(f"not a valid git branch name: {value!r}")
    if value == "main":
        raise argparse.ArgumentTypeError("refusing to use 'main' as the PR branch")
    return value


def _reviewers(values: List[str] | None) -> List[str]:
    """Flatten repeated/comma-separated `--reviewer` values, dropping blanks and duplicates."""
    out: List[str] = []
    for value in values or []:
        for name in value.split(","):
            name = name.strip()
            if name and name not in out:
                out.append(name)
    return out


def _upstream_arg(value: str) -> List[resolve_mod.UpstreamOverride]:
    """argparse type for `--upstream`: fail fast on malformed specs."""
    try:
        return resolve_mod.parse_overrides([value])
    except BumpRockError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _upstream(
    values: List[List[resolve_mod.UpstreamOverride]] | None,
) -> List[resolve_mod.UpstreamOverride]:
    """Flatten repeated `--upstream` values."""
    return [o for group in values or [] for o in group]


def _add_upstream_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--upstream",
        type=_upstream_arg,
        action="append",
        metavar="FROM=TO",
        help="Where an upstream Dockerfile lives at the target version, when the "
        "default lookup can't find it. FROM: org/repo or a header URL. TO: a "
        "GitHub blob URL (used verbatim), org/repo, org/repo@ref or @ref. "
        "Repeatable, or comma-separated.",
    )


def _llm_spec(value: str) -> str:
    """argparse type for `--llm`: fail fast on bad specs, fill in the default model."""
    try:
        provider, model = llm_mod.parse_llm_spec(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc
    return f"{provider}/{model}" if model else provider


def _build_client(args: argparse.Namespace) -> llm_mod.LLMClient:
    effort = None if args.reasoning_effort == "none" else args.reasoning_effort
    return llm_mod.build_client(args.llm, reasoning_effort=effort)


def cmd_parse(args: argparse.Namespace) -> int:
    """Implement `bump-rock parse <rock_dir>`."""
    doc = rockcraft.load(Path(args.rock_dir))
    refs = parse_all(doc.based_on_urls)
    _print_json(
        {
            "rockcraft_yaml": str(doc.path),
            "name": doc.name,
            "version": doc.version,
            "based_on": [
                {
                    "url": r.blob_url(),
                    "org": r.org,
                    "repo": r.repo,
                    "ref": r.ref,
                    "path": r.path,
                }
                for r in refs
            ],
        }
    )
    return 0


def cmd_validate_urls(args: argparse.Namespace) -> int:
    """Implement `bump-rock validate-urls <rock_dir> --target-version X`."""
    doc = rockcraft.load(Path(args.rock_dir))
    old_refs = parse_all(doc.based_on_urls)

    session = fetch_mod.retrying_session()
    token = _github_token_from_env()
    timeout = args.timeout

    resolver = resolve_mod.Resolver(
        session, token=token, timeout=timeout, overrides=_upstream(args.upstream)
    )
    results = []
    overall_ok = True
    for old_ref in old_refs:
        old_res = repair_mod.validate_or_repair(old_ref, session, timeout=timeout, token=token)
        new_res = resolver.resolve_new(old_res.ref if old_res.ok else old_ref, args.target_version)
        if not (old_res.ok and new_res.ok):
            overall_ok = False
        results.append(
            {
                "old": _validation_payload(old_res),
                "new": _validation_payload(new_res),
            }
        )

    _print_json({"ok": overall_ok, "urls": results})
    return 0 if overall_ok else 1


def _validation_payload(result: repair_mod.ValidationResult) -> dict:
    payload: dict = {
        "url": result.ref.blob_url(),
        "ok": result.ok,
    }
    if result.was_repaired and result.repaired_from is not None:
        payload["repaired_from"] = result.repaired_from.blob_url()
    if result.candidates:
        payload["candidates"] = [c.blob_url() for c in result.candidates]
    if result.notes:
        payload["notes"] = result.notes
    if result.error:
        payload["error"] = result.error
    return payload


def cmd_fetch(args: argparse.Namespace) -> int:
    """Implement `bump-rock fetch <rock_dir> --target-version X --out DIR`."""
    doc = rockcraft.load(Path(args.rock_dir))
    old_refs = parse_all(doc.based_on_urls)

    session = fetch_mod.retrying_session()
    token = _github_token_from_env()
    out_dir = Path(args.out)

    written: List[dict] = []
    resolved_pairs = _resolve_pairs(
        old_refs,
        args.target_version,
        session,
        args.timeout,
        token,
        _upstream(args.upstream),
    )
    for old_res, new_res in resolved_pairs:
        pair = fetch_mod.fetch_pair(old_res.ref, new_res.ref, session, timeout=args.timeout)
        paths = fetch_mod.write_pair_to_disk(pair, out_dir)
        written.append(
            {
                "old_url": old_res.ref.blob_url(),
                "new_url": new_res.ref.blob_url(),
                "old_path": str(paths["old"]),
                "new_path": str(paths["new"]),
            }
        )

    _print_json({"out": str(out_dir), "files": written})
    return 0


def _resolve_pairs(
    old_refs: List[UpstreamRef],
    target_version: str,
    session: requests.Session,
    timeout: int,
    token: str | None,
    overrides: List[resolve_mod.UpstreamOverride],
) -> List[Tuple[repair_mod.ValidationResult, repair_mod.ValidationResult]]:
    """Validate-or-repair each old ref and resolve its new counterpart.

    Returns the per-URL pair of `ValidationResult`s so callers can inspect
    whether either side was repaired (for the PR body's Reviewer follow-ups
    section) without re-running the validation.

    Raises BumpRockError if any ref cannot be resolved into a single, working
    URL — the caller surfaces that as a non-zero exit.
    """
    resolver = resolve_mod.Resolver(session, token=token, timeout=timeout, overrides=overrides)
    resolved: List[Tuple[repair_mod.ValidationResult, repair_mod.ValidationResult]] = []
    for old_ref in old_refs:
        old_res = repair_mod.validate_or_repair(old_ref, session, timeout=timeout, token=token)
        if not old_res.ok:
            raise BumpRockError(
                f"cannot resolve old upstream URL {old_ref.blob_url()}: {old_res.error}"
            )
        new_res = resolver.resolve_new(old_res.ref, target_version)
        if not new_res.ok:
            raise BumpRockError(
                f"cannot resolve new upstream URL {new_res.ref.blob_url()}: {new_res.error}"
            )
        resolved.append((old_res, new_res))
    return resolved


def cmd_generate(args: argparse.Namespace) -> int:
    """Implement `bump-rock generate <rock_dir> --target-version X --out DIR`.

    Runs the full pre-PR pipeline: parse, validate-or-repair, fetch, LLM
    generate (with the automatic checks and capped retries), then writes
    both the proposed rockcraft.yaml and debug artifacts to `--out`.
    """
    doc = rockcraft.load(Path(args.rock_dir))
    old_refs = parse_all(doc.based_on_urls)

    session = fetch_mod.retrying_session()
    token = _github_token_from_env()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    resolved_pairs = _resolve_pairs(
        old_refs,
        args.target_version,
        session,
        args.timeout,
        token,
        _upstream(args.upstream),
    )
    fetched: List[fetch_mod.DockerfilePair] = []
    for old_res, new_res in resolved_pairs:
        pair = fetch_mod.fetch_pair(old_res.ref, new_res.ref, session, timeout=args.timeout)
        fetch_mod.write_pair_to_disk(pair, out_dir)
        fetched.append(pair)

    client = _build_client(args)
    result = generate_mod.generate(
        client=client,
        doc=doc,
        pairs=fetched,
        target_version=args.target_version,
        max_retries=args.max_retries,
        rock_context=_rock_context(Path(args.rock_dir), args.context),
    )

    out_path = out_dir / "rockcraft.yaml.new"
    out_path.write_text(result.rockcraft_yaml)

    debug_path = out_dir / "llm_raw_responses.txt"
    with debug_path.open("w") as fp:
        for i, raw in enumerate(result.raw_responses, start=1):
            fp.write(f"=== attempt {i} ===\n{raw}\n\n")

    _print_json(
        {
            "ok": result.ok,
            "validator_errors": result.validator_errors,
            "rockcraft_yaml_new": str(out_path),
            "attempts": result.attempts,
            "llm": args.llm,
            "raw_responses_log": str(debug_path),
        }
    )
    return 0 if result.ok else 1


def cmd_run(args: argparse.Namespace) -> int:
    """Implement `bump-rock run <rock_dir> --target-version X --out DIR`.

    Full pre-PR pipeline: parse, validate-or-repair,
    fetch, then generate-+-sanity-test with capped retry. Operates on a
    copy of the rock folder under `<out>/work/` so the user's source tree
    is never touched.
    """
    rock_dir = Path(args.rock_dir)
    doc = rockcraft.load(rock_dir)
    old_refs = parse_all(doc.based_on_urls)

    session = fetch_mod.retrying_session()
    token = _github_token_from_env()
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    resolved_pairs = _resolve_pairs(
        old_refs,
        args.target_version,
        session,
        args.timeout,
        token,
        _upstream(args.upstream),
    )
    fetched: List[fetch_mod.DockerfilePair] = []
    for old_res, new_res in resolved_pairs:
        pair = fetch_mod.fetch_pair(old_res.ref, new_res.ref, session, timeout=args.timeout)
        fetch_mod.write_pair_to_disk(pair, out_dir)
        fetched.append(pair)

    work_dir = out_dir / "work"
    run_mod.prepare_work_dir(rock_dir, work_dir)

    client = _build_client(args)
    result = run_mod.run(
        client=client,
        doc=doc,
        pairs=fetched,
        target_version=args.target_version,
        work_dir=work_dir,
        max_sanity_attempts=args.max_sanity_attempts,
        max_llm_retries=args.max_retries,
        skip_tox=args.skip_tox,
        rock_context=_rock_context(rock_dir, args.context),
    )

    _write_attempt_artifacts(out_dir, result)

    # Defence in depth: confirm only rockcraft.yaml changed in work_dir.
    # Runs in both success and failure paths so the single-file invariant
    # is enforced even on best-effort PRs.
    try:
        run_mod.assert_only_rockcraft_changed(rock_dir, work_dir)
    except BumpRockError as exc:
        _print_json(
            {
                "ok": False,
                "attempts": len(result.attempts),
                "error": f"single-file constraint violated: {exc}",
                "work_dir": str(work_dir),
            }
        )
        return 1

    final_path = out_dir / "rockcraft.yaml.new"
    final_path.write_text(result.final_rockcraft_yaml or "")

    sanity_envs = (
        [] if args.skip_tox else [tr.env for tr in result.attempts[-1].test_results if tr.ok]
    )
    sanity_failure = _sanity_failure_summary(result) if not result.ok else None
    metadata = pr_mod.build_metadata(
        rock_name=rock_dir.name,
        old_version=doc.version,
        target_version=args.target_version,
        resolved_pairs=resolved_pairs,
        model=args.llm,
        attempts=len(result.attempts),
        sanity_envs_run=sanity_envs,
        skip_tox=args.skip_tox,
        sanity_ok=result.ok,
        sanity_failure=sanity_failure,
        workflow_run_url=_github_workflow_run_url(),
        summary=result.attempts[-1].summary,
        changes=[asdict(c) for c in result.attempts[-1].changes],
        reviewer_notes=[asdict(n) for n in result.attempts[-1].reviewer_notes],
        dockerfile_diffs=[generate_mod.dockerfile_diff(p) for p in fetched],
    )
    (out_dir / "metadata.json").write_text(json.dumps(metadata, indent=2))

    if result.ok:
        _print_json(
            {
                "ok": True,
                "attempts": len(result.attempts),
                "rockcraft_yaml_new": str(final_path),
                "metadata": str(out_dir / "metadata.json"),
                "work_dir": str(work_dir),
                "attempts_log_dir": str(out_dir / "attempts"),
            }
        )
        return 0

    _print_json(
        {
            "ok": False,
            "attempts": len(result.attempts),
            "error": result.final_error,
            "rockcraft_yaml_new": str(final_path),
            "metadata": str(out_dir / "metadata.json"),
            "work_dir": str(work_dir),
            "attempts_log_dir": str(out_dir / "attempts"),
            "note": (
                "Sanity tests failed but the generated rockcraft.yaml and "
                "metadata.json are still on disk. "
                + (
                    "Exiting 0 because --allow-sanity-failure is set; the "
                    "open-pr step will publish a draft PR for human review."
                    if args.allow_sanity_failure
                    else "Re-run with --allow-sanity-failure to publish a " "draft PR anyway."
                )
            ),
        }
    )
    return 0 if args.allow_sanity_failure else 1


def _sanity_failure_summary(result: run_mod.RunResult) -> dict:
    """Compact view of why the run failed; used by the PR body.

    Covers two failure modes:
      - tox sanity failed → per-attempt tox env + log tail.
      - generate validators failed → per-attempt validator error messages.
    """
    summary = {
        "error": result.final_error,
        "attempts": [],
    }
    for outcome in result.attempts:
        failed = run_mod.tox_mod.first_failure(outcome.test_results)
        summary["attempts"].append(
            {
                "attempt": outcome.attempt,
                "envs_run": [tr.env for tr in outcome.test_results],
                "failed_env": failed.env if failed else None,
                "returncode": failed.returncode if failed else None,
                "timed_out": failed.timed_out if failed else False,
                "log_tail": failed.log_tail if failed else "",
                "validator_errors": list(outcome.validator_errors),
            }
        )
    return summary


def _write_attempt_artifacts(out_dir: Path, result: run_mod.RunResult) -> None:
    """Persist a folder per outer attempt so failures can be inspected later.

    Each outer attempt writes:
      attempts/attempt-N/rockcraft.yaml       — the final candidate
      attempts/attempt-N/tox-<env>.log        — log tail per tox env run
      attempts/attempt-N/inner-K/raw-response.txt
      attempts/attempt-N/inner-K/validator-errors.txt  (only if non-empty)

    The inner subfolders capture every LLM call inside the wrapped
    `generate()` invocation, including ones that the validators rejected,
    so it's visible *why* a multi-retry generate succeeded or gave up.
    """
    attempts_dir = out_dir / "attempts"
    attempts_dir.mkdir(exist_ok=True)
    for outcome in result.attempts:
        adir = attempts_dir / f"attempt-{outcome.attempt}"
        adir.mkdir(exist_ok=True)
        (adir / "rockcraft.yaml").write_text(outcome.rockcraft_yaml)
        for tr in outcome.test_results:
            (adir / f"tox-{tr.env}.log").write_text(tr.log_tail)
        for inner_idx, raw in enumerate(outcome.inner_raw_responses, start=1):
            inner_dir = adir / f"inner-{inner_idx}"
            inner_dir.mkdir(exist_ok=True)
            (inner_dir / "raw-response.txt").write_text(raw)
            errors = (
                outcome.inner_validator_errors[inner_idx - 1]
                if inner_idx - 1 < len(outcome.inner_validator_errors)
                else []
            )
            if errors:
                (inner_dir / "validator-errors.txt").write_text("\n\n".join(errors))


def cmd_open_pr(args: argparse.Namespace) -> int:
    """Implement `bump-rock open-pr <target_repo> --out-dir DIR [--confirm]`.

    Reads `<out-dir>/metadata.json` + `<out-dir>/rockcraft.yaml.new` from a
    previous `bump-rock run` invocation, plans the branch + commit + PR
    body, and (only with `--confirm`) actually pushes the branch and opens
    the PR. Without `--confirm`, prints the full plan as JSON for review.
    """
    target_repo = Path(args.target_repo)
    out_dir = Path(args.out_dir)
    metadata_path = out_dir / "metadata.json"
    new_yaml_path = out_dir / "rockcraft.yaml.new"

    if not metadata_path.is_file():
        raise BumpRockError(f"metadata file not found: {metadata_path}")
    if not new_yaml_path.is_file():
        raise BumpRockError(f"generated rockcraft.yaml not found: {new_yaml_path}")
    if not (target_repo / ".git").is_dir():
        raise BumpRockError(f"target repo not a git checkout: {target_repo}")

    metadata = json.loads(metadata_path.read_text())
    rock_name = metadata["rock_name"]
    target_version = metadata["target_version"]
    new_yaml = new_yaml_path.read_text()

    rock_subdir = target_repo / rock_name
    if not (rock_subdir / "rockcraft.yaml").is_file():
        raise BumpRockError(
            f"rock folder not found in target repo: {rock_subdir} "
            "(does the target repo have this rock?)"
        )

    base_branch = args.branch or pr_mod.branch_name(rock_name, target_version)
    commit_msg = pr_mod.commit_message(rock_name, target_version)
    title = pr_mod.pr_title(rock_name, target_version)
    body = pr_mod.pr_body(metadata)
    draft = not metadata.get("sanity_ok", True)
    reviewers = _reviewers(args.reviewer)

    plan = {
        "target_repo": str(target_repo),
        "rock_name": rock_name,
        "target_version": target_version,
        "branch": base_branch,
        "commit_message": commit_msg,
        "pr_title": title,
        "pr_body_preview": body,
        "label": pr_mod.LABEL_AI_GENERATED,
        "draft": draft,
        "reviewers": reviewers,
    }

    if not args.confirm:
        plan["dry_run"] = True
        plan["note"] = (
            "Dry run. Re-run with --confirm to push and open the PR. "
            "Nothing was written to the target repo."
        )
        _print_json(plan)
        return 0

    git_ops_mod.assert_clean_main(target_repo)
    existing = git_ops_mod.remote_branches(target_repo)
    if args.branch:
        # An explicit name is used as-is: never suffixed, never reused.
        if args.branch in existing:
            raise BumpRockError(f"branch {args.branch!r} already exists on the target repo")
        branch = args.branch
    else:
        branch = pr_mod.branch_name_with_suffix(rock_name, target_version, existing)

    # Stage the change: overwrite the rock's rockcraft.yaml.
    (rock_subdir / "rockcraft.yaml").write_text(new_yaml)

    git_ops_mod.create_commit_push(
        target_repo,
        branch=branch,
        file_to_stage=f"{rock_name}/rockcraft.yaml",
        commit_message=commit_msg,
    )
    pr_url = git_ops_mod.create_pr(
        target_repo,
        head=branch,
        title=title,
        body=body,
        label=pr_mod.LABEL_AI_GENERATED,
        draft=draft,
    )
    reviewers_error = git_ops_mod.request_reviewers(target_repo, pr_url, reviewers)
    if reviewers_error:
        print(f"warning: could not request reviewers: {reviewers_error}", file=sys.stderr)

    _print_json(
        {
            "ok": True,
            "branch": branch,
            "pr_url": pr_url,
            "rock_name": rock_name,
            "target_version": target_version,
            "draft": draft,
            "reviewers": reviewers,
            "reviewers_error": reviewers_error,
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the top-level argparse parser."""
    parser = argparse.ArgumentParser(
        prog="bump-rock",
        description="Helpers for the rock-version-bump GitHub workflow.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_parse = sub.add_parser("parse", help="Parse a rock folder's rockcraft.yaml.")
    p_parse.add_argument("rock_dir", help="Path to the rock folder.")
    p_parse.set_defaults(func=cmd_parse)

    p_val = sub.add_parser(
        "validate-urls",
        help="Validate (and repair) old + new # Based on URLs for a target version.",
    )
    p_val.add_argument("rock_dir", help="Path to the rock folder.")
    p_val.add_argument("--target-version", required=True, help="New upstream version.")
    p_val.add_argument("--timeout", type=int, default=30, help="HTTP timeout (s).")
    _add_upstream_arg(p_val)
    p_val.set_defaults(func=cmd_validate_urls)

    p_fetch = sub.add_parser(
        "fetch",
        help="Fetch old + new Dockerfiles into a local directory.",
    )
    p_fetch.add_argument("rock_dir", help="Path to the rock folder.")
    p_fetch.add_argument("--target-version", required=True, help="New upstream version.")
    p_fetch.add_argument("--out", required=True, help="Output directory.")
    p_fetch.add_argument("--timeout", type=int, default=30, help="HTTP timeout (s).")
    _add_upstream_arg(p_fetch)
    p_fetch.set_defaults(func=cmd_fetch)

    p_gen = sub.add_parser(
        "generate",
        help="Call the LLM to produce an updated rockcraft.yaml.",
    )
    p_gen.add_argument("rock_dir", help="Path to the rock folder.")
    p_gen.add_argument("--target-version", required=True, help="New upstream version.")
    p_gen.add_argument("--out", required=True, help="Output directory.")
    p_gen.add_argument(
        "--llm",
        type=_llm_spec,
        default=llm_mod.DEFAULT_LLM,
        help="LLM as provider[/model]: copilot/<model>, openrouter/<vendor>/<model> "
        f"or mock (default: {llm_mod.DEFAULT_LLM}).",
    )
    p_gen.add_argument(
        "--reasoning-effort",
        choices=[*llm_mod.REASONING_EFFORTS, "none"],
        default=llm_mod.DEFAULT_REASONING_EFFORT,
        help="Model thinking effort, Copilot only (default: %(default)s).",
    )
    p_gen.add_argument(
        "--max-retries",
        type=_int_at_least(0),
        default=generate_mod.MAX_LLM_RETRIES,
        help="Additional attempts after the first if validation fails.",
    )
    p_gen.add_argument(
        "--context",
        type=_context_arg,
        default="",
        help="Extra rock-specific guidance for the LLM, added to the prompt after "
        f"the rock folder's {ROCK_AGENTS_FILE} (if any). Inline text, or @path to "
        "read it from a file (@@ for a literal leading @).",
    )
    p_gen.add_argument("--timeout", type=int, default=30, help="HTTP timeout (s).")
    _add_upstream_arg(p_gen)
    p_gen.set_defaults(func=cmd_generate)

    p_run = sub.add_parser(
        "run",
        help="Full pre-PR pipeline: generate + sanity tests with capped retry.",
    )
    p_run.add_argument("rock_dir", help="Path to the rock folder.")
    p_run.add_argument("--target-version", required=True, help="New upstream version.")
    p_run.add_argument("--out", required=True, help="Output directory.")
    p_run.add_argument(
        "--llm",
        type=_llm_spec,
        default=llm_mod.DEFAULT_LLM,
        help="LLM as provider[/model]: copilot/<model>, openrouter/<vendor>/<model> "
        f"or mock (default: {llm_mod.DEFAULT_LLM}).",
    )
    p_run.add_argument(
        "--reasoning-effort",
        choices=[*llm_mod.REASONING_EFFORTS, "none"],
        default=llm_mod.DEFAULT_REASONING_EFFORT,
        help="Model thinking effort, Copilot only (default: %(default)s).",
    )
    p_run.add_argument(
        "--max-retries",
        type=_int_at_least(0),
        default=generate_mod.MAX_LLM_RETRIES,
        help="Extra LLM calls within one sanity attempt when the answer fails "
        "the automatic checks; the errors are sent back to the model.",
    )
    p_run.add_argument(
        "--max-sanity-attempts",
        type=_int_at_least(1),
        default=run_mod.MAX_SANITY_ATTEMPTS,
        help="Sanity attempts before giving up (each = LLM generation + tox).",
    )
    p_run.add_argument(
        "--skip-tox",
        action="store_true",
        help="Skip the tox sanity pipeline (local prompt iteration only).",
    )
    p_run.add_argument(
        "--allow-sanity-failure",
        action="store_true",
        help="Exit 0 even if sanity tests fail. The generated rockcraft.yaml "
        "and metadata.json are still written so a follow-up `open-pr` can "
        "publish a draft PR for human review.",
    )
    p_run.add_argument(
        "--context",
        type=_context_arg,
        default="",
        help="Extra rock-specific guidance for the LLM, added to the prompt after "
        f"the rock folder's {ROCK_AGENTS_FILE} (if any). Inline text, or @path to "
        "read it from a file (@@ for a literal leading @).",
    )
    p_run.add_argument("--timeout", type=int, default=30, help="HTTP timeout (s).")
    _add_upstream_arg(p_run)
    p_run.set_defaults(func=cmd_run)

    p_pr = sub.add_parser(
        "open-pr",
        help="Apply the generated rockcraft.yaml to a target repo and open a PR.",
    )
    p_pr.add_argument(
        "target_repo",
        help="Path to a local clone of the target rocks repo (must be on main).",
    )
    p_pr.add_argument(
        "--out-dir",
        required=True,
        help="Output directory from a prior `bump-rock run` (must contain "
        "metadata.json and rockcraft.yaml.new).",
    )
    p_pr.add_argument(
        "--branch",
        type=_branch_name,
        default=None,
        help="Branch to push the change to (default: chore/bump-<rock>-to-<version>, with a "
        "timestamp suffix if taken). A custom branch must not exist on the remote yet.",
    )
    p_pr.add_argument(
        "--reviewer",
        action="append",
        metavar="USER_OR_ORG/TEAM",
        help="Request a review from a user or an org/team (e.g. canonical/mlops). "
        "Repeat the flag or pass a comma-separated list. Default: none.",
    )
    p_pr.add_argument(
        "--confirm",
        action="store_true",
        help="Actually push the branch and open the PR. Without this flag, "
        "the command runs in dry-run mode and prints the plan.",
    )
    p_pr.set_defaults(func=cmd_open_pr)

    return parser


def _configure_logging() -> None:
    """Emit progress lines to stderr so GitHub Actions surfaces them live."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )


def main(argv: List[str] | None = None) -> int:
    """Console entry point."""
    _configure_logging()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except BumpRockError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
