# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""Tests for resolving upstream Dockerfiles at the target version."""

import pytest
import requests
import responses
from src import resolve
from src.errors import BumpRockError
from src.urls import UpstreamRef

API = "https://api.github.com"
OLD = UpstreamRef(org="old", repo="proj", ref="v1.0.0", path="images/app/Dockerfile")


def _raw(ref, repo="old/proj"):
    return f"https://raw.githubusercontent.com/{repo}/{ref.ref}/{ref.path}"


def _resolver(*overrides):
    return resolve.Resolver(requests.Session(), overrides=resolve.parse_overrides(overrides))


def _repo(repo, full_name=None):
    responses.get(f"{API}/repos/{repo}", json={"full_name": full_name or repo})


def _commit(repo, ref, status=200):
    responses.get(f"{API}/repos/{repo}/commits/{ref}", status=status, body="sha")


def test_parse_override_forms():
    by_repo, by_url, exact = resolve.parse_overrides(
        [
            "old/proj=new/proj@v2, " "https://github.com/old/proj/blob/v1/a/Dockerfile=@v9",
            "old/proj=https://github.com/x/y/blob/main/b/Dockerfile",
        ]
    )
    assert (by_repo.to_repo, by_repo.to_ref, by_repo.exact) == (("new", "proj"), "v2", None)
    assert (by_url.from_path, by_url.to_repo, by_url.to_ref) == ("a/Dockerfile", None, "v9")
    assert exact.exact == UpstreamRef("x", "y", "main", "b/Dockerfile")


@pytest.mark.parametrize("spec", ["old/proj", "old=new/proj", "old/proj=", "old/proj=new/proj@"])
def test_parse_override_rejects_malformed(spec):
    with pytest.raises(BumpRockError):
        resolve.parse_override(spec)


@pytest.mark.parametrize(
    "target,expected",
    [("1.11.0", ["1.11.0", "v1.11.0"]), ("v2.18.0", ["v2.18.0", "2.18.0"])],
)
def test_tag_candidates(target, expected):
    assert resolve.tag_candidates(target) == expected


@responses.activate
def test_resolve_follows_repo_rename_and_tag_scheme():
    _repo("old/proj", "neworg/proj")
    _commit("neworg/proj", "1.1.0", status=422)
    _commit("neworg/proj", "v1.1.0")
    new = UpstreamRef("neworg", "proj", "v1.1.0", OLD.path)
    responses.get(_raw(new, "neworg/proj"), body="FROM x")

    res = _resolver().resolve_new(OLD, "1.1.0")

    assert res.ok and res.ref == new
    assert res.repaired_from == OLD.with_ref("1.1.0")
    assert any("renamed or moved to `neworg/proj`" in n for n in res.notes)
    assert any("tag is `v1.1.0`" in n for n in res.notes)


@responses.activate
def test_resolve_missing_tag_suggests_override():
    _repo("old/proj")
    for ref in ("v1.1.0", "1.1.0"):
        _commit("old/proj", ref, status=404)
    responses.get(f"{API}/repos/old/proj/tags?per_page=5", json=[{"name": "v1.0.0"}])

    res = _resolver().resolve_new(OLD, "v1.1.0")

    assert not res.ok
    assert "latest tags: v1.0.0" in res.error
    assert "--upstream old/proj=<org>/<repo>" in res.error


@responses.activate
def test_resolve_repo_override():
    _repo("new/proj")
    _commit("new/proj", "v1.1.0")
    new = UpstreamRef("new", "proj", "v1.1.0", OLD.path)
    responses.get(_raw(new, "new/proj"), body="FROM x")

    res = _resolver("old/proj=new/proj").resolve_new(OLD, "v1.1.0")

    assert res.ok and res.ref == new
    assert "repo set to `new/proj` by `--upstream`" in res.notes


@responses.activate
def test_resolve_exact_override_skips_lookups():
    target = "https://github.com/x/y/blob/main/b/Dockerfile"
    responses.get("https://raw.githubusercontent.com/x/y/main/b/Dockerfile", body="FROM x")

    res = _resolver(f"{OLD.blob_url()}={target}").resolve_new(OLD, "v1.1.0")

    assert res.ok and res.ref.blob_url() == target
    assert len(responses.calls) == 1


def _moved_setup(files=None):
    _repo("old/proj")
    _commit("old/proj", "v1.1.0")
    responses.get(_raw(OLD.with_ref("v1.1.0")), status=404)
    responses.get(
        f"{API}/repos/old/proj/compare/v1.0.0...v1.1.0",
        json={"files": files or []},
    )


@responses.activate
def test_resolve_moved_file_from_compare_rename():
    _moved_setup(
        [{"status": "renamed", "previous_filename": OLD.path, "filename": "app/Dockerfile.cpu"}]
    )
    new = UpstreamRef("old", "proj", "v1.1.0", "app/Dockerfile.cpu")
    responses.get(_raw(new), body="FROM x")

    res = _resolver().resolve_new(OLD, "v1.1.0")

    assert res.ok and res.ref == new
    assert any("renamed upstream" in n for n in res.notes)


def _tree(*paths):
    responses.get(
        f"{API}/repos/old/proj/git/trees/v1.1.0?recursive=1",
        json={"tree": [{"path": p, "type": "blob"} for p in paths]},
    )


@responses.activate
def test_resolve_moved_file_picks_most_similar_candidate():
    _moved_setup()
    _tree("a/Dockerfile", "b/Dockerfile", "README.md")
    old_text = "FROM python\nRUN pip install app\nCOPY . /app\nCMD app\n"
    responses.get(_raw(OLD), body=old_text)
    responses.get(_raw(OLD.with_ref("v1.1.0").with_path("a/Dockerfile")), body="FROM go\n")
    similar = old_text.replace("CMD app", "CMD app --serve")
    responses.get(_raw(OLD.with_ref("v1.1.0").with_path("b/Dockerfile")), body=similar)

    res = _resolver().resolve_new(OLD, "v1.1.0")

    assert res.ok and res.ref.path == "b/Dockerfile"
    assert any("most similar of 2 candidates" in n for n in res.notes)


@responses.activate
def test_resolve_moved_file_ambiguous_fails_with_hint():
    _moved_setup()
    _tree("a/Dockerfile", "b/Dockerfile")
    responses.get(_raw(OLD), body="FROM python\n")
    for path in ("a/Dockerfile", "b/Dockerfile"):
        responses.get(_raw(OLD.with_ref("v1.1.0").with_path(path)), body="FROM python\n")

    res = _resolver().resolve_new(OLD, "v1.1.0")

    assert not res.ok
    assert "cannot tell which file replaced" in res.error
    assert f"--upstream {OLD.blob_url()}=" in res.error
