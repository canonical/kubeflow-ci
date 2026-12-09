# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""Subprocess wrapper for tox commands.

The wrapper captures combined stdout+stderr, returns a tail of the log
(capped to keep prompt sizes sane for the sanity-attempt feedback loop), and
surfaces a structured TestResult instead of raising on non-zero exit.
When an env fails after rockcraft wrote a new log file, an excerpt of that
log (error lines + tail) is appended: `rockcraft pack` prints only a short
summary, while the actual apt/build errors live in its log file.
No per-env time limits are enforced — `tox -e <env>` runs until it
finishes on its own.
"""

from __future__ import annotations

import collections
import logging
import os
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Protocol

log = logging.getLogger("bump-rock.tox")

DEFAULT_SANITY_PIPELINE: List[str] = ["pack", "export-to-docker", "sanity"]

LOG_TAIL_LINES = 200
ROCKCRAFT_LOG_TAIL_LINES = 100
ROCKCRAFT_LOG_MAX_ERROR_LINES = 40

# Lines in a rockcraft log that usually pinpoint why a build failed. Kept
# specific: logs are tens of thousands of lines and full of package names
# like `liberror-perl`.
_ROCKCRAFT_ERROR_RE = re.compile(
    r"\bE: "
    r"|Unable to locate package"
    r"|has no installation candidate"
    r"|No matching distribution found"
    r"|Could not find a version that satisfies"
    r"|returned non-zero exit status"
    r"|failed with exit code"
    r"|command not found"
    r"|\bFailed to "
    r"|\bERROR\b"
    r"|\berror:"
    r"|Traceback \(most recent call last\)"
)
# Leading `:: ` (managed-instance) markers and timestamps, possibly repeated.
_ROCKCRAFT_PREFIX_RE = re.compile(r"^(?::: |\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\.\d+ )+")

# Credentials the bump-rock process holds that the rock's own tox envs
# (often `passenv = *`) must not see: they run code from the recipe under test.
SECRET_ENV_VARS = frozenset(
    {
        "COPILOT_GITHUB_TOKEN",
        "OPENROUTER_API_KEY",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "ACTIONS_RUNTIME_TOKEN",
        "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    }
)


def scrubbed_env() -> dict:
    """Return a copy of the current environment without `SECRET_ENV_VARS`."""
    return {k: v for k, v in os.environ.items() if k not in SECRET_ENV_VARS}


@dataclass
class TestResult:
    """Outcome of a single `tox -e <env>` invocation."""

    env: str
    ok: bool
    returncode: int
    log_tail: str
    timed_out: bool = False


class ToxRunner(Protocol):
    """Anything that can run `tox -e <env>` inside a rock folder."""

    def run(self, env: str, *, cwd: Path) -> TestResult: ...

    def clean(self, *, cwd: Path) -> None: ...


class SubprocessToxRunner:
    """The real tox runner: shells out to `tox -e <env>`.

    Runs tox without the credentials in `SECRET_ENV_VARS`. Streams each
    line of tox output to stderr the moment it arrives so the
    GitHub Actions log shows live progress, while keeping a bounded ring
    buffer of the most recent lines to surface as the log tail (for the
    inner LLM retry loop and for the workflow artifact).
    """

    def __init__(self, rockcraft_log_dir: Optional[Path] = None):
        self.rockcraft_log_dir = rockcraft_log_dir or default_rockcraft_log_dir()

    def clean(self, *, cwd: Path) -> None:
        """Run `rockcraft clean` so the next pack starts from a fresh build instance.

        rockcraft reuses the build instance of a project directory, and with it
        files a previous attempt's scriptlets left outside the part dirs (e.g.
        `/opt/conda`). Best-effort: a failure is logged, not raised.
        """
        log.info("running `rockcraft clean` (cwd=%s)", cwd)
        try:
            proc = subprocess.run(
                ["rockcraft", "clean"],
                cwd=str(cwd),
                env=scrubbed_env(),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError as exc:
            log.warning("  -> `rockcraft clean` could not run: %s", exc)
            return
        if proc.returncode != 0:
            log.warning(
                "  -> `rockcraft clean` failed rc=%d: %s",
                proc.returncode,
                _tail_text(proc.stdout or "", 20),
            )

    def run(self, env: str, *, cwd: Path) -> TestResult:
        log.info("starting `tox -e %s` (cwd=%s)", env, cwd)
        started_at = time.time()
        t0 = time.monotonic()
        proc = subprocess.Popen(
            ["tox", "-e", env],
            cwd=str(cwd),
            env=scrubbed_env(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )

        tail: collections.deque = collections.deque(maxlen=LOG_TAIL_LINES)
        prefix = f"[tox -e {env}] "

        assert proc.stdout is not None  # for type checkers
        for line in proc.stdout:
            # Strip the trailing newline for the streamed prefix copy,
            # but keep it for the ring buffer so reconstructing the
            # tail preserves shape.
            stripped = line.rstrip("\n")
            sys.stderr.write(prefix + stripped + "\n")
            sys.stderr.flush()
            tail.append(stripped)
        proc.wait()

        elapsed = time.monotonic() - t0
        rc = proc.returncode
        ok = rc == 0
        log.info(
            "  -> `tox -e %s` finished rc=%d in %.1fs",
            env,
            rc,
            elapsed,
        )
        log_tail = "\n".join(tail)
        if not ok:
            excerpt = rockcraft_log_excerpt(self.rockcraft_log_dir, since=started_at)
            if excerpt:
                log_tail = f"{log_tail}\n\n{excerpt}"
        return TestResult(
            env=env,
            ok=ok,
            returncode=rc,
            log_tail=log_tail,
        )


def default_rockcraft_log_dir() -> Path:
    """Return where rockcraft writes its per-run log files."""
    state = os.environ.get("XDG_STATE_HOME") or str(Path.home() / ".local" / "state")
    return Path(state) / "rockcraft" / "log"


def rockcraft_log_excerpt(log_dir: Path, *, since: float) -> str:
    """Summarise the newest rockcraft log written at or after `since`.

    Returns the matching error lines (deduplicated, last
    `ROCKCRAFT_LOG_MAX_ERROR_LINES`) followed by the last
    `ROCKCRAFT_LOG_TAIL_LINES` lines, timestamps stripped. Returns "" when
    no such log exists (e.g. the env never ran rockcraft).
    """
    try:
        candidates = [p for p in log_dir.glob("rockcraft-*.log") if p.stat().st_mtime >= since]
    except OSError:
        return ""
    if not candidates:
        return ""
    newest = max(candidates, key=lambda p: p.stat().st_mtime)
    try:
        text = newest.read_text(errors="replace")
    except OSError:
        return ""

    lines = [_ROCKCRAFT_PREFIX_RE.sub("", line) for line in text.splitlines()]
    errors = list(dict.fromkeys(line for line in lines if _ROCKCRAFT_ERROR_RE.search(line)))
    parts = [f"--- rockcraft log excerpt ({newest.name}) ---"]
    if errors:
        parts.append("error lines:")
        parts.extend(errors[-ROCKCRAFT_LOG_MAX_ERROR_LINES:])
        parts.append("")
    parts.append(f"last {ROCKCRAFT_LOG_TAIL_LINES} lines:")
    parts.extend(lines[-ROCKCRAFT_LOG_TAIL_LINES:])
    return "\n".join(parts)


def _tail_text(text: str, max_lines: int = LOG_TAIL_LINES) -> str:
    """Return the last `max_lines` lines of `text`."""
    lines = text.splitlines()
    return "\n".join(lines[-max_lines:])


def run_sanity_pipeline(
    rock_dir: Path,
    *,
    runner: Optional[ToxRunner] = None,
    envs: Optional[List[str]] = None,
) -> List[TestResult]:
    """Run the sanity-test pipeline against `rock_dir`.

    Starts with `runner.clean` so every attempt builds from scratch. Returns
    the list of TestResult objects, stopping at the first failure so the
    caller can feed the failing log back to the LLM.
    """
    runner = runner or SubprocessToxRunner()
    envs = envs or DEFAULT_SANITY_PIPELINE

    runner.clean(cwd=rock_dir)

    results: List[TestResult] = []
    for env in envs:
        result = runner.run(env, cwd=rock_dir)
        results.append(result)
        if not result.ok:
            break
    return results


def first_failure(results: List[TestResult]) -> Optional[TestResult]:
    """Return the first failing TestResult, or None if all passed."""
    for r in results:
        if not r.ok:
            return r
    return None
