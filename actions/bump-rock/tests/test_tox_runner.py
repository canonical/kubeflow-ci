# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.
"""Tests for the tox runner wrapper."""

import os
from unittest.mock import MagicMock, patch

from src import tox_runner


def test_tail_truncates():
    text = "\n".join(str(i) for i in range(500))
    tail = tox_runner._tail_text(text, max_lines=10)
    assert tail.splitlines() == [str(i) for i in range(490, 500)]


def _fake_popen(lines, returncode=0):
    """Build a Popen-like mock whose .stdout iterates `lines`."""
    proc = MagicMock()
    proc.stdout = iter(lines)
    proc.returncode = returncode
    proc.wait = MagicMock(return_value=returncode)
    proc.kill = MagicMock()
    return proc


def test_subprocess_runner_success(tmp_path):
    proc = _fake_popen(["building...\n", "ok\n"], returncode=0)
    with patch("subprocess.Popen", return_value=proc) as popen_mock:
        result = tox_runner.SubprocessToxRunner().run("pack", cwd=tmp_path)
    assert result.ok is True
    assert result.returncode == 0
    assert "ok" in result.log_tail
    assert "building..." in result.log_tail
    args = popen_mock.call_args.args[0]
    assert args == ["tox", "-e", "pack"]
    assert popen_mock.call_args.kwargs["cwd"] == str(tmp_path)


def test_subprocess_runner_hides_credentials(tmp_path, monkeypatch):
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "secret")
    monkeypatch.setenv("OPENROUTER_API_KEY", "secret")
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setenv("GH_TOKEN", "secret")
    monkeypatch.setenv("SOME_ROCK_SETTING", "kept")
    with patch("subprocess.Popen", return_value=_fake_popen([])) as popen_mock:
        tox_runner.SubprocessToxRunner().run("sanity", cwd=tmp_path)
    env = popen_mock.call_args.kwargs["env"]
    assert "secret" not in env.values()
    assert env["SOME_ROCK_SETTING"] == "kept"


def test_subprocess_runner_nonzero(tmp_path):
    proc = _fake_popen(["boom\n", "err\n"], returncode=1)
    with patch("subprocess.Popen", return_value=proc):
        result = tox_runner.SubprocessToxRunner().run("sanity", cwd=tmp_path)
    assert result.ok is False
    assert result.returncode == 1
    assert "boom" in result.log_tail
    assert "err" in result.log_tail


def _write_rockcraft_log(log_dir, name, lines):
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / name
    path.write_text("".join(f":: 2026-11-26 13:58:32.257 {line}\n" for line in lines))
    return path


def test_subprocess_runner_appends_new_rockcraft_log_on_failure(tmp_path):
    log_dir = tmp_path / "logs"
    stale = _write_rockcraft_log(log_dir, "rockcraft-old.log", ["E: stale failure"])
    os.utime(stale, (0, 0))

    def popen(*args, **kwargs):
        _write_rockcraft_log(
            log_dir,
            "rockcraft-new.log",
            [
                "Get:1 liberror-perl",
                "E: Unable to locate package python3.9-venv",
                *[f"line {i}" for i in range(150)],
            ],
        )
        return _fake_popen(["Failed to run the build script for part 'x'.\n"], returncode=1)

    with patch("subprocess.Popen", side_effect=popen):
        result = tox_runner.SubprocessToxRunner(rockcraft_log_dir=log_dir).run(
            "pack", cwd=tmp_path
        )

    tail = result.log_tail
    assert "rockcraft log excerpt (rockcraft-new.log)" in tail
    assert "\nE: Unable to locate package python3.9-venv\n" in tail  # timestamp stripped
    assert "liberror-perl" not in tail
    assert "stale failure" not in tail
    assert "line 149" in tail and "line 49" not in tail


def test_subprocess_runner_skips_rockcraft_log_on_success(tmp_path):
    log_dir = tmp_path / "logs"

    def popen(*args, **kwargs):
        _write_rockcraft_log(log_dir, "rockcraft-new.log", ["E: something"])
        return _fake_popen(["ok\n"], returncode=0)

    with patch("subprocess.Popen", side_effect=popen):
        result = tox_runner.SubprocessToxRunner(rockcraft_log_dir=log_dir).run(
            "pack", cwd=tmp_path
        )
    assert result.log_tail == "ok"


def test_subprocess_runner_streams_to_stderr(tmp_path, capsys):
    proc = _fake_popen(["line-one\n", "line-two\n"], returncode=0)
    with patch("subprocess.Popen", return_value=proc):
        tox_runner.SubprocessToxRunner().run("pack", cwd=tmp_path)
    captured = capsys.readouterr()
    assert "[tox -e pack] line-one" in captured.err
    assert "[tox -e pack] line-two" in captured.err


class _StubRunner:
    """Minimal ToxRunner test double."""

    def __init__(self, outcomes):
        self.outcomes = outcomes
        self.calls = []

    def clean(self, *, cwd):
        self.calls.append({"env": "clean", "cwd": cwd})

    def run(self, env, *, cwd):
        self.calls.append({"env": env, "cwd": cwd})
        outcome = self.outcomes.pop(0)
        return tox_runner.TestResult(
            env=env,
            ok=outcome,
            returncode=0 if outcome else 1,
            log_tail="ok" if outcome else "fail",
        )


def test_run_sanity_pipeline_stops_on_first_failure(tmp_path):
    stub = _StubRunner([True, False])
    results = tox_runner.run_sanity_pipeline(tmp_path, runner=stub)
    assert [r.env for r in results] == ["pack", "export-to-docker"]
    assert [r.ok for r in results] == [True, False]
    assert [c["env"] for c in stub.calls] == ["clean", "pack", "export-to-docker"]


def test_run_sanity_pipeline_all_pass(tmp_path):
    stub = _StubRunner([True, True, True])
    results = tox_runner.run_sanity_pipeline(tmp_path, runner=stub)
    assert [r.env for r in results] == tox_runner.DEFAULT_SANITY_PIPELINE
    assert all(r.ok for r in results)


def test_first_failure_returns_first():
    results = [
        tox_runner.TestResult(env="pack", ok=True, returncode=0, log_tail=""),
        tox_runner.TestResult(env="sanity", ok=False, returncode=1, log_tail="x"),
    ]
    assert tox_runner.first_failure(results).env == "sanity"


def test_first_failure_returns_none_when_all_pass():
    results = [tox_runner.TestResult(env="pack", ok=True, returncode=0, log_tail="")]
    assert tox_runner.first_failure(results) is None


def test_subprocess_runner_clean_is_best_effort(tmp_path, monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "secret")
    failed = MagicMock(returncode=1, stdout="no instance")
    with patch("subprocess.run", return_value=failed) as run_mock:
        tox_runner.SubprocessToxRunner().clean(cwd=tmp_path)
    assert run_mock.call_args.args[0] == ["rockcraft", "clean"]
    assert run_mock.call_args.kwargs["cwd"] == str(tmp_path)
    assert "GH_TOKEN" not in run_mock.call_args.kwargs["env"]
    with patch("subprocess.run", side_effect=FileNotFoundError("rockcraft")):
        tox_runner.SubprocessToxRunner().clean(cwd=tmp_path)
