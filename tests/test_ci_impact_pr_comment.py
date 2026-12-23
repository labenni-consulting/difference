"""The PR comment: data diff, link alone when that fails, and no report of another push."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from ci_impact import __main__ as cli
from ci_impact import pr_comment as P

URL = "https://example.test/ci/diff?pr=7"
HEAD = "0123456789abcdef0123456789abcdef01234567"


def _payload():
    names = ("fct_x", "merged_elsewhere")
    return {
        "commit_sha": HEAD[:9], "modified": list(names), "model_edges": [], "pii": {"columns": [], "models": []},
        "models": [{"name": n, "path": f"models/{n}.sql"} for n in names],
        "datadiff": {"enabled": True, "ci_partial": True, "skipped": [], "models": [
            {"model": n, "status": "changed", "origin": "own", "rows_same": 7, "rows_changed": 3, "rows_added": 0,
             "rows_removed": 0, "columns": []} for n in names]},
    }


@pytest.fixture
def run(tmp_path, monkeypatch):
    """``ci_impact pr-comment`` with a faked GitHub; returns the comment and the step output."""
    def _run(payload="default", files=({"filename": "models/fct_x.sql"},), url=URL):
        report, out, step = tmp_path / "impact.json", tmp_path / "comment.md", tmp_path / "step"
        if payload is not None:
            report.write_text(payload if payload == "" else json.dumps(_payload() if payload == "default" else payload))

        def fake(api_url, token):
            assert api_url == "https://api.github.com/repos/o/r/pulls/7/files?per_page=100" and token == "t"
            if isinstance(files, Exception):
                raise files
            return list(files)

        monkeypatch.setattr(P, "list_paginated", fake)
        monkeypatch.setenv("GITHUB_TOKEN", "t")
        monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
        monkeypatch.setenv("GITHUB_OUTPUT", str(step))
        monkeypatch.setattr(sys, "argv", ["ci_impact", "pr-comment", "--pr", "7", "--input", str(report),
                                          "--page-url", url, "--output", str(out)])
        assert cli._main() == 0
        return out.read_text(), step.read_text()
    return _run


def test_own_model_is_open_and_the_merged_one_is_folded(run):
    body, step = run()
    assert URL in body and "**Deze PR wijzigt 1 model:**" in body
    own, _, rest = body.partition("<b>Niet van deze PR: 1 tabel</b>")
    assert "`fct_x`" in own and "`merged_elsewhere`" not in own and "`merged_elsewhere`" in rest
    assert step == "only_update=false\n"


def test_old_name_of_a_renamed_model_belongs_to_the_pr(run):
    body, _ = run(files=[{"filename": "models/fct_x.sql", "previous_filename": "models/merged_elsewhere.sql"}])
    assert "**Deze PR wijzigt 2 modellen:**" in body and "Niet van deze PR" not in body


def test_data_diff_without_a_deployed_page(run):
    body, _ = run(url="")
    assert "niet uitgerold" in body and "`fct_x`" in body


@pytest.mark.parametrize("payload", [None, ""])
def test_no_report_only_replaces_an_old_comment(run, payload):
    body, step = run(payload=payload)
    assert "geen impactrapport" in body and step == "only_update=true\n"


@pytest.mark.parametrize("url, link", [(URL, URL), ("", "niet uitgerold")])
@pytest.mark.parametrize("broken", [{"payload": []}, {"files": RuntimeError("GitHub API down")}, {"files": []}])
def test_link_only_when_the_data_diff_fails(run, capsys, broken, url, link):
    body, step = run(url=url, **broken)
    assert link in body and "fct_x" not in body and "niet in dit comment" in body
    log = capsys.readouterr()
    assert step == "only_update=false\n" and "::warning::" in log.out and "Traceback" in log.err


# An empty head: started by hand, nothing to compare with.
@pytest.mark.parametrize("commit, head, code", [
    (HEAD[:9], HEAD, 0), ("fedcba987", HEAD, 3), (None, HEAD, 3), ("", HEAD, 3), ("fedcba987", "", 0)])
def test_check_report_accepts_only_the_latest_push(tmp_path, monkeypatch, commit, head, code):
    report = tmp_path / "impact.json"
    report.write_text(json.dumps({"commit_sha": commit}))
    monkeypatch.setattr(sys, "argv", ["ci_impact", "check-report", "--input", str(report), "--head-sha", head])
    assert cli._main() == code


@pytest.mark.parametrize("content, code, error", [
    ('{"commit_sha": "fedcba987"}', 3, ""), ('{"commit_sha": "0123', 1, "JSONDecodeError"),
    (None, 1, "FileNotFoundError")])
def test_check_report_crash_does_not_look_stale(tmp_path, content, code, error):
    report = tmp_path / "impact.json"
    if content is not None:
        report.write_text(content)
    src = str(Path(P.__file__).parents[1])
    done = subprocess.run([sys.executable, "-m", "ci_impact", "check-report", "--input", str(report), "--head-sha", HEAD],
                          capture_output=True, text=True, check=False, env={**os.environ, "PYTHONPATH": src})
    assert done.returncode == code and error in done.stderr
