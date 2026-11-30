# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""Resolve where each upstream Dockerfile lives at the target version.

The naive answer, the old URL with its ref swapped for the target version,
breaks when upstream reorganises between releases. `Resolver.resolve_new`
handles, in order:

1. `--upstream` overrides: a component moved to another repo, or a layer
   tracks a different project/version than the rest of the rock.
2. Repo renames/transfers: the GitHub API reports the current name.
3. Tag spelling: the target as given, then with the leading `v` toggled.
4. Moved/renamed Dockerfiles: rename info from the compare API, else the
   files at the new ref with the same basename, picked by content
   similarity to the old Dockerfile when several match.

Every step that deviates from the naive URL adds a note that ends up in the
PR's reviewer follow-ups. Nothing is guessed without an HTTP re-validation.
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import quote

import requests

from .errors import BumpRockError, UpstreamFetchError, UpstreamRepairError
from .fetch import fetch_text
from .repair import DEFAULT_TIMEOUT, GITHUB_API, ValidationResult, _check, list_repo_tree
from .urls import UpstreamRef, parse

log = logging.getLogger("bump-rock.resolve")

# Candidates fetched for the content-similarity tie-break, and the scores a
# winner needs: an absolute floor plus a margin over the runner-up.
MAX_SIMILARITY_CANDIDATES = 20
MIN_SIMILARITY = 0.5
MIN_SIMILARITY_MARGIN = 0.1

_REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")


@dataclass(frozen=True)
class UpstreamOverride:
    """One `--upstream FROM=TO` mapping.

    FROM is `org/repo` (every Dockerfile from that repo) or a header URL
    (that Dockerfile only; its ref is ignored). TO is a full URL (used
    verbatim), `org/repo`, `org/repo@ref` or `@ref`; parts left out keep
    their resolved value.
    """

    from_repo: Tuple[str, str]
    from_path: Optional[str] = None
    to_repo: Optional[Tuple[str, str]] = None
    to_ref: Optional[str] = None
    to_path: Optional[str] = None

    def matches(self, ref: UpstreamRef) -> bool:
        if _repo_key(ref.org, ref.repo) != _repo_key(*self.from_repo):
            return False
        return self.from_path is None or self.from_path == ref.path

    @property
    def exact(self) -> Optional[UpstreamRef]:
        """The verbatim target when TO was a full URL."""
        if self.to_repo and self.to_ref and self.to_path:
            return UpstreamRef(*self.to_repo, ref=self.to_ref, path=self.to_path)
        return None


def parse_override(spec: str) -> UpstreamOverride:
    """Parse one `FROM=TO` spec. Raises BumpRockError on malformed input."""
    if spec.count("=") != 1:
        raise BumpRockError(f"--upstream expects FROM=TO, got {spec!r}")
    src, dst = (part.strip() for part in spec.split("="))
    if src.startswith(("http://", "https://")):
        src_ref = parse(src)
        from_repo: Tuple[str, str] = (src_ref.org, src_ref.repo)
        from_path: Optional[str] = src_ref.path
    elif _REPO_RE.match(src):
        org, repo = src.split("/")
        from_repo, from_path = (org, repo), None
    else:
        raise BumpRockError(f"--upstream FROM must be org/repo or a GitHub URL, got {src!r}")

    if dst.startswith(("http://", "https://")):
        dst_ref = parse(dst)
        return UpstreamOverride(
            from_repo, from_path, (dst_ref.org, dst_ref.repo), dst_ref.ref, dst_ref.path
        )
    repo_part, _, ref_part = dst.partition("@")
    if (repo_part and not _REPO_RE.match(repo_part)) or ("@" in dst and not ref_part):
        raise BumpRockError(
            f"--upstream TO must be a GitHub URL, org/repo, org/repo@ref or @ref, got {dst!r}"
        )
    if not repo_part and not ref_part:
        raise BumpRockError(f"--upstream TO is empty in {spec!r}")
    to_repo = tuple(repo_part.split("/")) if repo_part else None
    return UpstreamOverride(from_repo, from_path, to_repo, ref_part or None)  # type: ignore[arg-type]


def parse_overrides(values: Iterable[str]) -> List[UpstreamOverride]:
    """Parse repeated `--upstream` values; each may hold comma/space-separated specs."""
    return [
        parse_override(spec) for value in values for spec in re.split(r"[,\s]+", value) if spec
    ]


def tag_candidates(target_version: str) -> List[str]:
    """Spellings of `target_version` to try: as given, then with `v` toggled."""
    if re.match(r"^[vV]\d", target_version):
        return [target_version, target_version[1:]]
    return [target_version, f"v{target_version}"]


def similarity(a: str, b: str) -> float:
    """Line-based similarity ratio between two files (0..1)."""
    return difflib.SequenceMatcher(None, a.splitlines(), b.splitlines(), autojunk=False).ratio()


def _repo_key(org: str, repo: str) -> Tuple[str, str]:
    return org.lower(), repo.lower()


class Resolver:
    """Resolve new upstream refs, caching GitHub API lookups across URLs."""

    def __init__(
        self,
        session: requests.Session,
        *,
        token: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        overrides: Sequence[UpstreamOverride] = (),
    ):
        self.session = session
        self.token = token
        self.timeout = timeout
        self.overrides = list(overrides)
        self._repos: Dict[Tuple[str, str], Tuple[str, str]] = {}
        self._refs: Dict[Tuple[str, str, str], bool] = {}

    def _api(self, path: str, accept: str = "application/vnd.github+json") -> requests.Response:
        headers = {"Accept": accept}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return self.session.get(f"{GITHUB_API}{path}", headers=headers, timeout=self.timeout)

    def _override_for(self, ref: UpstreamRef) -> Optional[UpstreamOverride]:
        # A URL-level override beats a repo-level one.
        matching = [o for o in self.overrides if o.matches(ref)]
        matching.sort(key=lambda o: o.from_path is None)
        return matching[0] if matching else None

    def canonical_repo(self, org: str, repo: str) -> Tuple[str, str]:
        """Current `(org, repo)` of a possibly renamed/transferred repo."""
        key = _repo_key(org, repo)
        if key not in self._repos:
            canonical = (org, repo)
            try:
                resp = self._api(f"/repos/{org}/{repo}")
                if resp.status_code == 200:
                    full_name = resp.json().get("full_name", "")
                    if full_name.count("/") == 1:
                        canonical = tuple(full_name.split("/"))  # type: ignore[assignment]
            except (requests.RequestException, ValueError) as exc:
                log.warning("  -> repo lookup for %s/%s failed: %s", org, repo, exc)
            self._repos[key] = canonical
        return self._repos[key]

    def ref_exists(self, org: str, repo: str, ref: str) -> bool:
        """True iff `ref` (tag, branch or SHA) resolves to a commit."""
        key = (*_repo_key(org, repo), ref)
        if key not in self._refs:
            resp = self._api(
                f"/repos/{org}/{repo}/commits/{quote(ref, safe='')}",
                accept="application/vnd.github.sha",
            )
            self._refs[key] = resp.status_code == 200
        return self._refs[key]

    def _recent_tags(self, org: str, repo: str, limit: int = 5) -> List[str]:
        try:
            resp = self._api(f"/repos/{org}/{repo}/tags?per_page={limit}")
            return [t["name"] for t in resp.json()] if resp.status_code == 200 else []
        except (requests.RequestException, ValueError, KeyError, TypeError):
            return []

    def resolve_ref(self, org: str, repo: str, target_version: str) -> str:
        """Return the spelling of `target_version` that exists in `org/repo`."""
        tried = tag_candidates(target_version)
        for candidate in tried:
            if self.ref_exists(org, repo, candidate):
                return candidate
        tags = self._recent_tags(org, repo)
        raise UpstreamRepairError(
            f"no ref for version {target_version!r} in {org}/{repo} (tried "
            + ", ".join(tried)
            + ")"
            + (f"; latest tags: {', '.join(tags)}" if tags else "")
            + f". If the project moved, pass --upstream {org}/{repo}=<org>/<repo>."
        )

    def resolve_new(self, old: UpstreamRef, target_version: str) -> ValidationResult:
        """Find `old`'s Dockerfile at `target_version`. Never raises on lookup failures."""
        naive = old.with_ref(target_version)
        try:
            ref, notes = self._resolve(old, target_version)
        except (UpstreamRepairError, requests.RequestException) as exc:
            log.warning("  -> %s", exc)
            return ValidationResult(ref=naive, ok=False, error=str(exc))
        log.info("  -> resolved %s", ref.blob_url())
        return ValidationResult(
            ref=ref, ok=True, repaired_from=naive if ref != naive else None, notes=notes
        )

    def _resolve(self, old: UpstreamRef, target_version: str) -> Tuple[UpstreamRef, List[str]]:
        log.info("resolving %s at %s", old.blob_url(), target_version)
        notes: List[str] = []
        override = self._override_for(old)
        if override and override.exact:
            ref = override.exact
            self._require(ref, "--upstream target")
            return ref, [f"set by `--upstream` to {ref.blob_url()}"]

        org, repo = old.org, old.repo
        if override and override.to_repo:
            org, repo = override.to_repo
            notes.append(f"repo set to `{org}/{repo}` by `--upstream`")
        canonical = self.canonical_repo(org, repo)
        if _repo_key(*canonical) != _repo_key(org, repo):
            notes.append(f"`{org}/{repo}` was renamed or moved to `{'/'.join(canonical)}`")
        org, repo = canonical

        if override and override.to_ref:
            ref_name = override.to_ref
            if not self.ref_exists(org, repo, ref_name):
                raise UpstreamRepairError(f"--upstream ref {ref_name!r} not found in {org}/{repo}")
            notes.append(f"ref set to `{ref_name}` by `--upstream`")
        else:
            ref_name = self.resolve_ref(org, repo, target_version)
            if ref_name != target_version:
                notes.append(f"upstream tag is `{ref_name}`, not `{target_version}`")

        candidate = UpstreamRef(org, repo, ref_name, old.path)
        found, error = _check(candidate, self.session, self.timeout)
        if error:
            raise UpstreamRepairError(error)
        if found:
            return candidate, notes
        path, how = self._find_moved(old, candidate)
        notes.append(f"`{old.path}` moved to `{path}` ({how})")
        return UpstreamRef(org, repo, ref_name, path), notes

    def _require(self, ref: UpstreamRef, what: str) -> None:
        found, error = _check(ref, self.session, self.timeout)
        if error:
            raise UpstreamRepairError(error)
        if not found:
            raise UpstreamRepairError(f"{what} {ref.blob_url()} not found")

    def _find_moved(self, old: UpstreamRef, new: UpstreamRef) -> Tuple[str, str]:
        """Locate `old.path` at `new`'s repo/ref. Returns (path, how it was found)."""
        renamed = self._renamed_in_compare(old, new)
        if renamed:
            self._require(new.with_path(renamed), "renamed file")
            return renamed, "renamed upstream"

        paths = list_repo_tree(
            new.org, new.repo, new.ref, self.session, timeout=self.timeout, token=self.token
        )
        matches = [p for p in paths if p.rsplit("/", 1)[-1] == old.basename]
        if not matches:
            parent = old.path.rsplit("/", 2)[-2] if "/" in old.path else ""
            matches = [
                p
                for p in paths
                if "dockerfile" in p.rsplit("/", 1)[-1].lower()
                and (p.rsplit("/", 2)[-2] if "/" in p else "") == parent
            ]
        hint = f"If it moved elsewhere, pass --upstream {old.blob_url()}=<new blob URL>."
        if not matches:
            raise UpstreamRepairError(
                f"{old.path} not found in {new.org}/{new.repo}@{new.ref} and no file "
                f"named {old.basename!r} there. {hint}"
            )
        if len(matches) == 1:
            self._require(new.with_path(matches[0]), "moved file")
            return matches[0], f"only file named `{old.basename}`"
        return self._most_similar(old, new, matches, hint)

    def _renamed_in_compare(self, old: UpstreamRef, new: UpstreamRef) -> Optional[str]:
        if self.canonical_repo(old.org, old.repo) != (new.org, new.repo):
            return None
        try:
            resp = self._api(
                f"/repos/{new.org}/{new.repo}/compare/"
                f"{quote(old.ref, safe='')}...{quote(new.ref, safe='')}"
            )
            files = resp.json().get("files", []) if resp.status_code == 200 else []
        except (requests.RequestException, ValueError, AttributeError) as exc:
            log.warning("  -> compare %s...%s failed: %s", old.ref, new.ref, exc)
            return None
        for f in files:
            if f.get("status") == "renamed" and f.get("previous_filename") == old.path:
                return f.get("filename")
        return None

    def _most_similar(
        self, old: UpstreamRef, new: UpstreamRef, paths: List[str], hint: str
    ) -> Tuple[str, str]:
        listed = ", ".join(paths[:10]) + (" ..." if len(paths) > 10 else "")
        if len(paths) > MAX_SIMILARITY_CANDIDATES:
            raise UpstreamRepairError(
                f"{len(paths)} candidate files for {old.path} in {new.org}/{new.repo}@{new.ref} "
                f"({listed}). {hint}"
            )
        try:
            old_text = fetch_text(old, self.session, timeout=self.timeout)
            scored = sorted(
                (
                    (
                        similarity(
                            old_text,
                            fetch_text(new.with_path(p), self.session, timeout=self.timeout),
                        ),
                        p,
                    )
                    for p in paths
                ),
                reverse=True,
            )
        except UpstreamFetchError as exc:
            raise UpstreamRepairError(str(exc)) from exc
        (best, path), (second, _) = scored[0], scored[1]
        scores = ", ".join(f"{p} {s:.2f}" for s, p in scored[:5])
        if best < MIN_SIMILARITY or best - second < MIN_SIMILARITY_MARGIN:
            raise UpstreamRepairError(
                f"cannot tell which file replaced {old.path} in {new.org}/{new.repo}@{new.ref} "
                f"(similarity: {scores}). {hint}"
            )
        return path, f"most similar of {len(paths)} candidates: {scores}"
