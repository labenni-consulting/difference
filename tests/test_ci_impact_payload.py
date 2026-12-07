"""Contract tests for build_impact_payload (scripts/ci/ci_impact/payload.py).

Runs the payload builder against a tiny synthetic manifest pair with no PG, so it
exercises the manifest-only analysis (modified set, column/contract diffs,
exposures, removed models, tests, risk) deterministically.
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

import ci_impact as L

FIX = Path(__file__).parent / "fixtures"


def _build(current_manifest: Path | None = None):
    return L.build_impact_payload(
        pr_number="999",
        baseline_manifest=FIX / "baseline.json",
        current_manifest=current_manifest or FIX / "current.json",
        pg_dsn=None,
        force=False,
    )


def test_payload_has_expected_keys():
    p = _build()
    assert p is not None
    for k in (
        "pr_number", "worktree", "branch", "commit_sha", "risk", "modified",
        "ci_excluded_modified", "impact_models",
        "dag_models", "models", "tests", "exposures", "removed_models",
        "untested_new_columns", "incremental_full_refresh_gate",
    ):
        assert k in p, k
    assert p["worktree"] and p["branch"] and p["commit_sha"]
    assert p["incremental_full_refresh_gate"]["triggered"] is False
    assert set(p["modified"]) == {"dim_fixture", "mart_fixture"}
    assert p["ci_excluded_modified"] == []
    assert "ci_exclude" in (p.get("labels") or {})


def test_ci_excluded_modified_from_manifest_tag():
    data = json.loads((FIX / "current.json").read_text())
    data["nodes"]["model.vantilburg_dwh.dim_fixture"]["tags"] = ["ci_exclude"]
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
        json.dump(data, tmp)
        path = Path(tmp.name)
    try:
        p = _build(current_manifest=path)
        assert p is not None
        assert p["ci_excluded_modified"] == ["dim_fixture"]
    finally:
        path.unlink(missing_ok=True)


def test_risk_high_with_breaking_and_removed():
    p = _build()
    assert p["risk"]["level"] == "high"
    reasons = " ".join(p["risk"]["reasons"]).lower()
    assert "breaking contract" in reasons
    assert "removed model" in reasons


def test_contract_breaking_detected():
    p = _build()
    dim = next(m for m in p["models"] if m["name"] == "dim_fixture")
    cc = dim["contract_changes"]
    assert cc["enforced"] is True
    assert ("label", "type_changed") in {
        (b["column"], b["kind"]) for b in cc["breaking"]
    }
    assert "label_norm" in cc["added"]


def test_exposures_and_removed_models():
    p = _build()
    assert any(
        e["name"] == "pbi_fixture" and "dim_fixture" in e["triggered_by"]
        for e in p["exposures"]
    )
    assert any(r["name"] == "removed_fixture" for r in p["removed_models"])


def test_untested_new_columns_flagged():
    p = _build()
    flat = {(u["model"], c) for u in p["untested_new_columns"] for c in u["columns"]}
    assert ("dim_fixture", "label_norm") in flat


def test_tests_coverage_without_run_results():
    p = _build()
    assert p["tests"]["total"] == 1
    assert p["tests"]["have_status"] is False


def test_dag_models_are_modified_plus_downstream_only():
    p = _build()
    assert p is not None
    assert set(p["dag_models"]) == set(p["impact_models"])
    assert set(p["dag_models"]) == set(p["modified"])


def test_git_state_fallbacks_for_container_and_detached_ci(tmp_path, monkeypatch):
    from ci_impact.analysis import current_branch, current_commit_sha, current_worktree

    for var in (
        "CI_IMPACT_WORKTREE", "CI_IMPACT_BRANCH", "CI_IMPACT_COMMIT",
        "DBT_IN_CONTAINER", "GITHUB_ACTIONS", "GITHUB_HEAD_REF",
        "GITHUB_REF_NAME", "GITHUB_PR_HEAD_SHA", "GITHUB_SHA",
    ):
        monkeypatch.delenv(var, raising=False)

    monkeypatch.setenv("DBT_IN_CONTAINER", "1")
    monkeypatch.setenv("GITHUB_HEAD_REF", "feat/saleplanner-theme")
    monkeypatch.setenv("GITHUB_PR_HEAD_SHA", "785509b06deadbeef")
    assert current_worktree(str(tmp_path)) == "slim-ci"
    assert current_branch(str(tmp_path)) == "feat/saleplanner-theme"
    assert current_commit_sha(str(tmp_path)) == "785509b06"


def _test_only_manifests(tmp_path: Path, *, add_test: bool) -> tuple[Path, Path]:
    """Baseline and a current manifest with identical models; optionally one new singular test."""
    baseline = json.loads((FIX / "baseline.json").read_text())
    current = json.loads(json.dumps(baseline))
    if add_test:
        uid = "test.vantilburg_dwh.assert_dim_fixture_reconciles"
        current["nodes"][uid] = {
            "name": "assert_dim_fixture_reconciles",
            "resource_type": "test",
            "package_name": "vantilburg_dwh",
            "original_file_path": "tests/assert_dim_fixture_reconciles.sql",
            "checksum": {"name": "sha256", "checksum": "abc"},
            "depends_on": {"nodes": ["model.vantilburg_dwh.dim_fixture"]},
        }
        current.pop("child_map", None)
    base_path = tmp_path / "baseline.json"
    cur_path = tmp_path / "current.json"
    base_path.write_text(json.dumps(baseline))
    cur_path.write_text(json.dumps(current))
    return base_path, cur_path


def test_test_only_pr_gets_payload_for_models_under_changed_tests(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=True)
    p = L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    assert p is not None
    assert p["modified"] == []
    assert p["modified_tests"] == ["assert_dim_fixture_reconciles"]
    assert p["impact_models"] == ["dim_fixture"]
    assert p["dag_models"] == ["dim_fixture"]


def test_no_model_and_no_test_change_gives_no_payload(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    assert (
        L.build_impact_payload(
            pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
        )
        is None
    )


def test_test_only_markdown_names_changed_tests(tmp_path):
    from ci_impact.report import build_report

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    result = build_report(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    assert result is not None
    md, _ = result
    assert "**Changed tests**" in md
    assert "`assert_dim_fixture_reconciles`" in md
    assert "**Models read by the changed tests**" in md
    assert "Impact closure (downstream)" not in md
