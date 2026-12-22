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


def test_payload_ci_page_url_uses_template(monkeypatch):
    from ci_impact import payload as payload_mod

    cfg = {
        **payload_mod.load_config(),
        "ci_page_url_template": "https://x-impact{pr}.example/ci/overview?pr={pr}",
    }
    monkeypatch.setattr(payload_mod, "load_config", lambda: cfg)
    assert _build()["ci_page_url"] == "https://x-impact999.example/ci/overview?pr=999"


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


TEST_UID = "test.vantilburg_dwh.assert_dim_fixture_reconciles"
DIM_UID = "model.vantilburg_dwh.dim_fixture"


def _edit_both(base: Path, cur: Path, fn) -> None:
    """Apply fn(baseline_dict, current_dict) and write both manifests back."""
    b, c = json.loads(base.read_text()), json.loads(cur.read_text())
    fn(b, c)
    base.write_text(json.dumps(b))
    cur.write_text(json.dumps(c))


def _add_model(manifest: dict, name: str, parent: str | None = None, tags=()) -> str:
    uid = f"model.vantilburg_dwh.{name}"
    manifest["nodes"][uid] = {
        "name": name,
        "resource_type": "model",
        "package_name": "vantilburg_dwh",
        "checksum": {"name": "sha256", "checksum": f"{name}1"},
        "depends_on": {"nodes": [parent] if parent else []},
        "tags": list(tags),
    }
    manifest.setdefault("child_map", {}).setdefault(uid, [])
    if parent:
        manifest["child_map"].setdefault(parent, []).append(uid)
    return uid


def _build_paths(base: Path, cur: Path, **kw):
    return L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None,
        force=False, **kw,
    )


def _pbi_exposure(model_uid: str) -> dict:
    return {
        "exposure.vantilburg_dwh.pbi_fixture": {
            "name": "pbi_fixture", "type": "dashboard", "label": "PBI Fixture",
            "url": "https://example/pbi", "maturity": None,
            "depends_on": {"nodes": [model_uid]},
        }
    }


def test_edited_singular_test_is_detected(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=True)

    def edit(b, c):
        b["nodes"][TEST_UID] = json.loads(json.dumps(c["nodes"][TEST_UID]))
        c["nodes"][TEST_UID]["checksum"]["checksum"] = "changed"

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert p["modified_tests"] == ["assert_dim_fixture_reconciles"]


def test_unchanged_test_is_not_a_changed_test(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=True)
    _edit_both(
        base, cur, lambda b, c: b["nodes"].__setitem__(TEST_UID, json.loads(json.dumps(c["nodes"][TEST_UID])))
    )
    assert _build_paths(base, cur) is None


def test_test_from_dependency_package_is_ignored(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=True)

    def edit(b, c):
        c["nodes"][TEST_UID]["package_name"] = "elementary"

    _edit_both(base, cur, edit)
    assert _build_paths(base, cur) is None


def test_models_under_tests_ignores_dependency_package_models():
    from ci_impact.manifest import models_under_tests

    manifest = {
        "metadata": {"project_name": "vantilburg_dwh"},
        "nodes": {
            "model.vantilburg_dwh.mine": {
                "name": "mine", "resource_type": "model", "package_name": "vantilburg_dwh",
            },
            "model.elementary.theirs": {
                "name": "theirs", "resource_type": "model", "package_name": "elementary",
            },
            "test.vantilburg_dwh.t": {
                "name": "t", "resource_type": "test", "package_name": "vantilburg_dwh",
                "depends_on": {"nodes": ["model.vantilburg_dwh.mine", "model.elementary.theirs"]},
            },
        },
    }
    assert models_under_tests(manifest, {"test.vantilburg_dwh.t"}) == {"mine"}


def test_mixed_pr_counts_changed_test_on_model_outside_closure(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    other_uid = ""

    def edit(b, c):
        nonlocal other_uid
        _add_model(b, "other_fixture")
        other_uid = _add_model(c, "other_fixture")
        c["nodes"][DIM_UID]["checksum"]["checksum"] = "edited"
        c["nodes"][TEST_UID] = {
            "name": "assert_other_ok", "resource_type": "test",
            "package_name": "vantilburg_dwh",
            "checksum": {"name": "sha256", "checksum": "t1"},
            "depends_on": {"nodes": [other_uid]},
        }
        c["exposures"] = _pbi_exposure(other_uid)

    _edit_both(base, cur, edit)
    rr = tmp_path / "run_results.json"
    rr.write_text(json.dumps({"results": [
        {"unique_id": TEST_UID, "status": "fail", "failures": 3, "message": "boom"}
    ]}))
    p = _build_paths(base, cur, run_results_path=rr)
    assert p is not None
    assert p["modified"] == ["dim_fixture"]
    assert "other_fixture" in p["impact_models"]
    assert p["tests"]["failed"] == 1
    assert p["exposures"] == []


def test_test_only_pr_has_no_exposure_risk(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=True)
    _edit_both(base, cur, lambda b, c: c.__setitem__("exposures", _pbi_exposure(DIM_UID)))
    p = _build_paths(base, cur)
    assert p is not None
    assert p["exposures"] == []
    assert p["risk"]["level"] == "low"


def test_pilot_only_test_only_pr_does_not_fan_out(tmp_path, monkeypatch):
    import ci_impact.payload as payload_mod

    base, cur = _test_only_manifests(tmp_path, add_test=True)

    def edit(b, c):
        for m in (b, c):
            m["nodes"][DIM_UID]["tags"] = ["pr_impact_pilot"]
            _add_model(m, "child_fixture", parent=DIM_UID)

    _edit_both(base, cur, edit)
    monkeypatch.setattr(
        payload_mod, "load_config", lambda: {"pilot_only": True, "pilot_tag": "pr_impact_pilot"}
    )
    p = _build_paths(base, cur)
    assert p is not None
    assert p["impact_models"] == ["dim_fixture"]


def test_pilot_only_mixed_pr_test_read_tagged_model_does_not_fan_out(tmp_path, monkeypatch):
    import ci_impact.payload as payload_mod

    base, cur = _test_only_manifests(tmp_path, add_test=False)
    other_uid = ""

    def edit(b, c):
        nonlocal other_uid
        for m in (b, c):
            _add_model(m, "exp_other_fixture", tags=["pr_impact_pilot"])
        other_uid = "model.vantilburg_dwh.exp_other_fixture"
        child_uid = _add_model(c, "child_fixture", parent=other_uid)
        _add_model(b, "child_fixture", parent=other_uid)
        c["nodes"][DIM_UID]["checksum"]["checksum"] = "edited"
        c["nodes"][TEST_UID] = {
            "name": "assert_other_ok", "resource_type": "test",
            "package_name": "vantilburg_dwh",
            "checksum": {"name": "sha256", "checksum": "t1"},
            "depends_on": {"nodes": [other_uid]},
        }
        c["exposures"] = _pbi_exposure(child_uid)

    _edit_both(base, cur, edit)
    monkeypatch.setattr(
        payload_mod, "load_config", lambda: {"pilot_only": True, "pilot_tag": "pr_impact_pilot"}
    )
    p = _build_paths(base, cur)
    assert p is not None
    assert "exp_other_fixture" in p["impact_models"]
    assert "child_fixture" not in p["impact_models"]
    assert p["exposures"] == []
    # The gate follows data change only: a test-read consumer export is not listed.
    assert "exp_other_fixture" not in p["incremental_full_refresh_gate"]["consumer_downstream"]


def test_pilot_only_keeps_only_changed_tests_on_models_in_the_view(tmp_path, monkeypatch):
    import ci_impact.payload as payload_mod

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    pilot_uid = "model.vantilburg_dwh.pilot_a"

    def edit(b, c):
        for m in (b, c):
            _add_model(m, "pilot_a", tags=["pr_impact_pilot"])
        c["nodes"][pilot_uid]["checksum"]["checksum"] = "edited"
        c["nodes"]["test.vantilburg_dwh.assert_pilot_a_ok"] = {
            "name": "assert_pilot_a_ok", "resource_type": "test", "package_name": "vantilburg_dwh",
            "checksum": {"name": "sha256", "checksum": "t2"}, "depends_on": {"nodes": [pilot_uid]},
        }

    _edit_both(base, cur, edit)
    monkeypatch.setattr(
        payload_mod, "load_config", lambda: {"pilot_only": True, "pilot_tag": "pr_impact_pilot"}
    )
    p = _build_paths(base, cur)
    assert p is not None
    # assert_dim_fixture_reconciles reads the untagged dim_fixture, which is not in the pilot view.
    assert p["modified_tests"] == ["assert_pilot_a_ok"]
    forced = L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=True
    )
    assert forced["modified_tests"] == ["assert_dim_fixture_reconciles", "assert_pilot_a_ok"]


def test_pilot_only_seed_prefers_tagged_modified_models(tmp_path, monkeypatch):
    """Pilot closure grows from the tagged *modified* models, not every tagged one in reach."""
    import ci_impact.payload as payload_mod

    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def edit(b, c):
        for m in (b, c):
            a_uid = _add_model(m, "pilot_a", tags=["pr_impact_pilot"])
            b_uid = _add_model(m, "pilot_b", parent=a_uid, tags=["pr_impact_pilot"])
            _add_model(m, "pilot_c", parent=b_uid)
        c["nodes"]["model.vantilburg_dwh.pilot_a"]["checksum"]["checksum"] = "edited"

    _edit_both(base, cur, edit)
    monkeypatch.setattr(
        payload_mod,
        "load_config",
        lambda: {"pilot_only": True, "pilot_tag": "pr_impact_pilot", "max_downstream_depth": 1},
    )
    p = _build_paths(base, cur)
    assert p is not None
    # Depth 1 from pilot_a reaches pilot_b; seeding from pilot_b too would add pilot_c.
    assert {"pilot_a", "pilot_b"} <= set(p["impact_models"])
    assert "pilot_c" not in p["impact_models"]


def test_test_only_markdown_has_no_directly_modified_heading(tmp_path):
    from ci_impact.report import build_report

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    result = build_report(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    assert result is not None
    assert "Directly modified" not in result[0]


GENERIC_UID = "test.vantilburg_dwh.unique_dim_fixture_id.abc123"
UNIT_UID = "unit_test.vantilburg_dwh.dim_fixture.test_fixture_rule"


def _generic_test(**over) -> dict:
    node = {
        "name": "unique_dim_fixture_id",
        "resource_type": "test",
        "package_name": "vantilburg_dwh",
        "checksum": {"name": "none", "checksum": ""},
        "config": {"severity": "error"},
        "test_metadata": {"name": "unique", "kwargs": {"column_name": "id"}},
        "depends_on": {"nodes": [DIM_UID]},
    }
    node.update(over)
    return node


def _unit_test(**over) -> dict:
    node = {
        "name": "test_fixture_rule",
        "package_name": "vantilburg_dwh",
        "model": "dim_fixture",
        "given": [{"input": "ref('x')", "rows": [{"a": 1}]}],
        "expect": {"rows": [{"a": 1}]},
        "depends_on": {"nodes": [DIM_UID]},
    }
    node.update(over)
    return node


def test_deleted_test_gets_payload_and_markdown(tmp_path):
    from ci_impact.report import build_report

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    _edit_both(
        base, cur, lambda b, c: (
            b["nodes"].__setitem__(TEST_UID, c["nodes"].pop(TEST_UID)),
        )
    )
    p = _build_paths(base, cur)
    assert p is not None
    assert p["removed_tests"] == ["assert_dim_fixture_reconciles"]
    assert p["modified_tests"] == []
    assert p["impact_models"] == ["dim_fixture"]
    md, _ = build_report(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    assert "**Removed tests**" in md
    assert "`assert_dim_fixture_reconciles`" in md
    assert "**Models read by the changed tests**" in md


def test_deleted_test_on_deleted_model_still_gets_a_page(tmp_path):
    """No model is left to show, but the page still lists what the PR deletes."""
    base, cur = _test_only_manifests(tmp_path, add_test=True)

    def edit(b, c):
        b["nodes"][TEST_UID] = c["nodes"].pop(TEST_UID)
        b["nodes"][TEST_UID]["depends_on"] = {"nodes": ["model.vantilburg_dwh.gone"]}

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert p["removed_tests"] == ["assert_dim_fixture_reconciles"]
    assert p["impact_models"] == []


def test_generic_test_config_change_is_detected(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def edit(b, c):
        b["nodes"][GENERIC_UID] = _generic_test()
        c["nodes"][GENERIC_UID] = _generic_test(config={"severity": "warn"})

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert p["modified_tests"] == ["unique_dim_fixture_id"]
    assert p["impact_models"] == ["dim_fixture"]


def test_generic_test_target_rendered_config_is_not_a_change(tmp_path):
    """Same unrendered config, different rendered severity (per target): not edited."""
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    raw = {"severity": "{{ 'warn' if target.name == 'ci' else 'error' }}"}

    def edit(b, c):
        b["nodes"][GENERIC_UID] = _generic_test(config={"severity": "error"}, unrendered_config=raw)
        c["nodes"][GENERIC_UID] = _generic_test(config={"severity": "warn"}, unrendered_config=raw)

    _edit_both(base, cur, edit)
    assert _build_paths(base, cur) is None

    _edit_both(
        base, cur,
        lambda b, c: c["nodes"][GENERIC_UID].__setitem__("unrendered_config", {"severity": "warn"}),
    )
    p = _build_paths(base, cur)
    assert p is not None and p["modified_tests"] == ["unique_dim_fixture_id"]


def test_changed_tests_list_is_capped_in_markdown():
    from ci_impact import report as R

    names = [f"t{i:03d}" for i in range(R.TEST_LIST_CAP + 7)]
    lines = R._capped_names(names)
    assert len(lines) == R.TEST_LIST_CAP + 1
    assert lines[-1] == "- … and 7 more"
    assert R._capped_names(["a"]) == ["- `a`"]


def test_generic_test_kwargs_change_is_detected_but_unchanged_is_not(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def same(b, c):
        b["nodes"][GENERIC_UID] = _generic_test()
        c["nodes"][GENERIC_UID] = _generic_test()

    _edit_both(base, cur, same)
    assert _build_paths(base, cur) is None

    def changed(b, c):
        c["nodes"][GENERIC_UID] = _generic_test(
            test_metadata={"name": "unique", "kwargs": {"column_name": "other"}}
        )

    _edit_both(base, cur, changed)
    p = _build_paths(base, cur)
    assert p is not None and p["modified_tests"] == ["unique_dim_fixture_id"]


def test_new_unit_test_gets_payload_for_its_model(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    _edit_both(base, cur, lambda b, c: c.setdefault("unit_tests", {}).__setitem__(UNIT_UID, _unit_test()))
    p = _build_paths(base, cur)
    assert p is not None
    assert p["modified_tests"] == ["test_fixture_rule"]
    assert p["impact_models"] == ["dim_fixture"]


def test_unit_test_without_depends_on_falls_back_to_model_field(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    _edit_both(
        base, cur,
        lambda b, c: c.setdefault("unit_tests", {}).__setitem__(UNIT_UID, _unit_test(depends_on={})),
    )
    p = _build_paths(base, cur)
    assert p is not None and p["impact_models"] == ["dim_fixture"]


def test_edited_unit_test_is_detected_and_unchanged_is_not(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def same(b, c):
        b.setdefault("unit_tests", {})[UNIT_UID] = _unit_test()
        c.setdefault("unit_tests", {})[UNIT_UID] = _unit_test()

    _edit_both(base, cur, same)
    assert _build_paths(base, cur) is None

    _edit_both(base, cur, lambda b, c: c["unit_tests"][UNIT_UID].__setitem__("expect", {"rows": [{"a": 2}]}))
    p = _build_paths(base, cur)
    assert p is not None and p["modified_tests"] == ["test_fixture_rule"]


def test_unit_test_with_string_checksum_is_compared(tmp_path):
    """dbt writes a unit test's checksum as a plain string, not a dict."""
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def same(b, c):
        b.setdefault("unit_tests", {})[UNIT_UID] = _unit_test(checksum="aaa")
        c.setdefault("unit_tests", {})[UNIT_UID] = _unit_test(checksum="aaa")

    _edit_both(base, cur, same)
    assert _build_paths(base, cur) is None

    _edit_both(base, cur, lambda b, c: c["unit_tests"][UNIT_UID].__setitem__("checksum", "bbb"))
    p = _build_paths(base, cur)
    assert p is not None and p["modified_tests"] == ["test_fixture_rule"]


def test_removed_unit_test_is_listed(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    _edit_both(base, cur, lambda b, c: b.setdefault("unit_tests", {}).__setitem__(UNIT_UID, _unit_test()))
    p = _build_paths(base, cur)
    assert p is not None
    assert p["removed_tests"] == ["test_fixture_rule"]
    assert p["impact_models"] == ["dim_fixture"]


def test_unit_test_from_dependency_package_is_ignored(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    _edit_both(
        base, cur,
        lambda b, c: c.setdefault("unit_tests", {}).__setitem__(
            "unit_test.elementary.m.t", _unit_test(package_name="elementary")
        ),
    )
    assert _build_paths(base, cur) is None


def test_test_diffs_without_tests_manifest_says_why(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=True)
    p = L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    assert p["test_diffs"] == {
        "enabled": False, "reason": "no compiled tests manifest (--tests-manifest)", "tests": [],
    }


def test_test_diffs_none_when_no_test_changed():
    from ci_impact.payload import _build_test_diffs

    assert _build_test_diffs(
        modified_tests=set(), tests_manifest=None, current={}, prod_baseline={}, cfg={}, pg_dsn=None,
        duckdb_path=None, prod_duckdb_path=None, base_ref="origin/main", root=".",
    ) is None


def test_test_diffs_run_with_tests_manifest(tmp_path, monkeypatch):
    import ci_impact.testdiff as td

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    tm = tmp_path / "tests_manifest.json"
    tm.write_text(json.dumps({"nodes": {}}))
    seen = {}

    def fake_build(**kw):
        seen.update(kw)
        return {"enabled": True, "reason": None, "tests": [{"name": "x"}]}

    monkeypatch.setattr(td, "build", fake_build)
    p = L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False,
        tests_manifest=tm,
    )
    assert p["test_diffs"]["tests"] == [{"name": "x"}]
    assert seen["test_uids"] == [TEST_UID]
    assert seen["tests_manifest"] == {"nodes": {}}


def test_build_report_passes_tests_manifest_to_payload(monkeypatch, tmp_path):
    from ci_impact import report as R

    seen = {}
    monkeypatch.setattr(R, "build_impact_payload", lambda **kw: seen.update(kw))
    tm = tmp_path / "tm.json"
    R.build_report(
        pr_number="1", baseline_manifest=tmp_path / "b.json", current_manifest=tmp_path / "c.json",
        pg_dsn=None, force=False, tests_manifest=tm,
    )
    assert seen["tests_manifest"] == tm


def test_test_diffs_sql_diff_comes_from_git_diff_for_path(tmp_path, monkeypatch):
    import ci_impact.payload as P
    import ci_impact.testdiff as td

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    tm = tmp_path / "tests_manifest.json"
    tm.write_text(json.dumps({"nodes": {}}))
    seen = {}
    monkeypatch.setattr(td, "build", lambda **kw: seen.update(kw) or {"enabled": True, "reason": None, "tests": []})
    monkeypatch.setattr(P, "git_diff_for_path", lambda path, ref, root: f"diff:{path}:{ref}:{root}")
    L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False, tests_manifest=tm,
    )
    out = seen["sql_diff_for"]("tests/x.sql")
    assert out.startswith("diff:tests/x.sql:origin/main:")


def test_test_diffs_gets_base_tests_and_modified_models(tmp_path, monkeypatch):
    import ci_impact.testdiff as td

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    tm = tmp_path / "tests_manifest.json"
    tm.write_text(json.dumps({"nodes": {}}))
    seen = {}
    monkeypatch.setattr(td, "build", lambda **kw: seen.update(kw) or {"enabled": True, "reason": None, "tests": []})
    L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False, tests_manifest=tm,
    )
    assert TEST_UID not in seen["base_test_uids"] and seen["modified_models"] == set()


def test_test_diffs_gets_non_empty_modified_models_and_base_tests(tmp_path, monkeypatch):
    import ci_impact.testdiff as td

    base, cur = _test_only_manifests(tmp_path, add_test=True)
    old_test = "test.vantilburg_dwh.assert_existing"

    def edit(b, c):
        for m in (b, c):
            m["nodes"][old_test] = {
                "name": "assert_existing", "resource_type": "test", "package_name": "vantilburg_dwh",
                "original_file_path": "tests/assert_existing.sql", "checksum": {"name": "sha256", "checksum": "e1"},
                "depends_on": {"nodes": [DIM_UID]},
            }
        c["nodes"][DIM_UID]["checksum"] = {"name": "sha256", "checksum": "changed"}

    _edit_both(base, cur, edit)
    tm = tmp_path / "tests_manifest.json"
    tm.write_text(json.dumps({"nodes": {}}))
    seen = {}
    monkeypatch.setattr(td, "build", lambda **kw: seen.update(kw) or {"enabled": True, "reason": None, "tests": []})
    L.build_impact_payload(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False, tests_manifest=tm,
    )
    assert seen["modified_models"] == {DIM_UID}
    assert seen["base_test_uids"] == {old_test}


def _disabled(manifest: dict, uid: str, node: dict) -> None:
    """dbt keeps an ``enabled=false`` node under ``disabled``, as a list, not under ``nodes``."""
    manifest.setdefault("disabled", {})[uid] = [node]


def test_deleted_model_that_was_already_switched_off_is_listed(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    off_uid = "model.vantilburg_dwh.fct_off"
    reader_uid = "model.vantilburg_dwh.int_off_reader"

    def edit(b, c):
        _disabled(b, off_uid, {"name": "fct_off", "resource_type": "model", "package_name": "vantilburg_dwh", "refs": []})
        _disabled(b, reader_uid, {
            "name": "int_off_reader", "resource_type": "model", "package_name": "vantilburg_dwh",
            "refs": [{"name": "fct_off", "package": None, "version": None}],
        })
        # Still switched off in the PR: not deleted, so not listed.
        _disabled(b, "model.vantilburg_dwh.still_off", {"name": "still_off", "resource_type": "model", "package_name": "vantilburg_dwh"})
        _disabled(c, "model.vantilburg_dwh.still_off", {"name": "still_off", "resource_type": "model", "package_name": "vantilburg_dwh"})
        # A switched-off model from an installed package is not the PR's.
        _disabled(b, "model.elementary.pkg_off", {"name": "pkg_off", "resource_type": "model", "package_name": "elementary"})

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    by = {r["name"]: r for r in p["removed_models"]}
    assert set(by) == {"fct_off", "int_off_reader"}
    assert by["fct_off"] == {"name": "fct_off", "former_children": ["int_off_reader"], "was_disabled": True}
    # Nothing built them, so they do not raise the risk on their own.
    assert "Removed model(s) that were already switched off: fct_off, int_off_reader" in p["risk"]["reasons"]
    assert not any(r.startswith("Removed model(s): ") for r in p["risk"]["reasons"])
    from ci_impact.report import build_report

    md, _ = build_report(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    assert "**Removed models**" in md
    assert "- `fct_off` (was already switched off)" in md


def test_model_switched_off_by_the_pr_is_flagged(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def edit(b, c):
        node = c["nodes"].pop(DIM_UID)
        _disabled(c, DIM_UID, node)
        c.pop("child_map", None)

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    dim = next(r for r in p["removed_models"] if r["name"] == "dim_fixture")
    assert dim.get("now_disabled") is True and not dim.get("was_disabled")


def test_deleted_test_that_was_already_switched_off_is_listed(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    gone = "test.vantilburg_dwh.relationships_fct_off_x"
    kept = "test.vantilburg_dwh.still_off_test"

    def edit(b, c):
        # It never ran, so even a dependency on a live model must not pull that model into the view.
        _disabled(b, gone, {"name": "relationships_fct_off_x", "resource_type": "test", "package_name": "vantilburg_dwh",
                            "depends_on": {"nodes": [DIM_UID]}, "refs": [{"name": "dim_fixture", "package": None, "version": None}]})
        _disabled(b, kept, {"name": "still_off_test", "resource_type": "test", "package_name": "vantilburg_dwh"})
        _disabled(c, kept, {"name": "still_off_test", "resource_type": "test", "package_name": "vantilburg_dwh"})

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert p["removed_tests"] == ["relationships_fct_off_x"]
    assert p["impact_models"] == []


PILOT = {"pilot_only": True, "pilot_tag": "pr_impact_pilot"}


def _pilot_cfg(monkeypatch):
    import ci_impact.payload as payload_mod

    monkeypatch.setattr(payload_mod, "load_config", lambda: PILOT)


def test_pilot_only_untagged_removal_gets_no_page(tmp_path, monkeypatch):
    _pilot_cfg(monkeypatch)
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    _edit_both(base, cur, lambda b, c: _add_model(b, "old_untagged"))
    assert _build_paths(base, cur) is None


def test_pilot_only_removal_of_switched_off_pilot_model_gets_a_page(tmp_path, monkeypatch):
    _pilot_cfg(monkeypatch)
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def edit(b, c):
        _disabled(b, "model.vantilburg_dwh.old_pilot", {
            "name": "old_pilot", "resource_type": "model", "package_name": "vantilburg_dwh",
            "config": {"tags": ["pr_impact_pilot"]},
        })

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert [r["name"] for r in p["removed_models"]] == ["old_pilot"]


def test_pilot_only_removed_switched_off_test_follows_the_tag_of_the_model_it_read(tmp_path, monkeypatch):
    _pilot_cfg(monkeypatch)
    gone = "test.vantilburg_dwh.relationships_off_x"

    def build(tagged: bool):
        sub = tmp_path / ("tagged" if tagged else "plain")
        sub.mkdir()
        base, cur = _test_only_manifests(sub, add_test=False)

        def edit(b, c):
            for m in (b, c):
                m["nodes"][DIM_UID]["tags"] = ["pr_impact_pilot"] if tagged else []
            _disabled(b, gone, {"name": "relationships_off_x", "resource_type": "test",
                                "package_name": "vantilburg_dwh", "depends_on": {"nodes": []},
                                "refs": [{"name": "dim_fixture", "package": None, "version": None}]})

        _edit_both(base, cur, edit)
        return _build_paths(base, cur)

    assert build(tagged=False) is None
    p = build(tagged=True)
    assert p is not None and p["removed_tests"] == ["relationships_off_x"]
    assert p["impact_models"] == []


def test_pilot_only_open_page_lists_removed_tests_on_non_pilot_models_too(tmp_path, monkeypatch):
    _pilot_cfg(monkeypatch)
    base, cur = _test_only_manifests(tmp_path, add_test=False)
    gone = "test.vantilburg_dwh.assert_plain_gone"

    def edit(b, c):
        pilot_uid = _add_model(b, "pilot_a", tags=["pr_impact_pilot"])
        _add_model(c, "pilot_a", tags=["pr_impact_pilot"])
        c["nodes"][pilot_uid]["checksum"]["checksum"] = "edited"
        b["nodes"][gone] = {
            "name": "assert_plain_gone", "resource_type": "test", "package_name": "vantilburg_dwh",
            "checksum": {"name": "sha256", "checksum": "t1"}, "depends_on": {"nodes": [DIM_UID]},
        }

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert "pilot_a" in p["impact_models"]
    # dim_fixture is not a pilot model; once the page is open every removal is listed.
    assert p["removed_tests"] == ["assert_plain_gone"]


def test_same_named_switched_off_package_model_does_not_turn_a_deletion_into_switched_off(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def edit(b, c):
        _add_model(b, "stg_orders")
        _disabled(c, "model.elementary.stg_orders", {"name": "stg_orders", "resource_type": "model", "package_name": "elementary"})

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert [r for r in p["removed_models"] if r["name"] == "stg_orders"] == [
        {"name": "stg_orders", "former_children": []}
    ]


def test_package_model_that_reads_a_deleted_switched_off_model_is_not_its_child(tmp_path):
    base, cur = _test_only_manifests(tmp_path, add_test=False)

    def edit(b, c):
        _disabled(b, "model.vantilburg_dwh.fct_x", {"name": "fct_x", "resource_type": "model", "package_name": "vantilburg_dwh", "refs": []})
        _disabled(b, "model.elementary.pkg_reader", {
            "name": "pkg_reader", "resource_type": "model", "package_name": "elementary",
            "refs": [{"name": "fct_x", "package": None, "version": None}],
        })

    _edit_both(base, cur, edit)
    p = _build_paths(base, cur)
    assert p is not None
    assert p["removed_models"] == [{"name": "fct_x", "former_children": [], "was_disabled": True}]


def test_removed_models_list_in_the_comment_is_capped(tmp_path):
    from ci_impact.report import TEST_LIST_CAP, build_report

    base, cur = _test_only_manifests(tmp_path, add_test=False)
    n = TEST_LIST_CAP + 10

    def edit(b, c):
        for i in range(n):
            _disabled(b, f"model.vantilburg_dwh.m{i:03d}", {"name": f"m{i:03d}", "resource_type": "model", "package_name": "vantilburg_dwh", "refs": []})

    _edit_both(base, cur, edit)
    md, _ = build_report(
        pr_number="999", baseline_manifest=base, current_manifest=cur, pg_dsn=None, force=False
    )
    section = md.split("**Removed models**")[1]
    assert section.count("(was already switched off)") == TEST_LIST_CAP
    assert "- … and 10 more" in section


def test_ci_sample_window_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv("CI_SAMPLE_START", "2026-11-01")
    monkeypatch.setenv("CI_SAMPLE_END", "2026-12-01")
    assert _build()["ci_sample"] == {"start": "2026-11-01", "end": "2026-12-01"}
    monkeypatch.delenv("CI_SAMPLE_END")
    assert _build()["ci_sample"] == {"start": "2026-11-01", "end": None}
    monkeypatch.delenv("CI_SAMPLE_START")
    assert _build()["ci_sample"] is None


def test_pii_marks_of_prod_and_model_path_of_removed_models(tmp_path):
    base, cur, prod = (tmp_path / f"{n}.json" for n in ("base", "cur", "prod"))
    for path, source in ((base, "baseline.json"), (cur, "current.json"), (prod, "baseline.json")):
        path.write_text((FIX / source).read_text())

    def edit(b, _):
        uid = _add_model(b, "old_model")
        b["nodes"][uid]["original_file_path"] = "models/old_model.sql"
        off = "model.vantilburg_dwh.old_off"
        b.setdefault("disabled", {})[off] = [{"name": "old_off", "resource_type": "model",
                                              "package_name": "vantilburg_dwh",
                                              "original_file_path": "models/old_off.sql"}]

    _edit_both(base, cur, edit)
    marked = json.loads(prod.read_text())
    marked["nodes"][DIM_UID]["columns"]["klantreferentie"] = {"meta": {"pii": True}}
    prod.write_text(json.dumps(marked))
    p = _build_paths(base, cur, prod_baseline_manifest=prod)
    assert "klantreferentie" in p["pii"]["columns"]
    by = {r["name"]: r for r in p["removed_models"]}
    assert by["old_model"]["path"] == "models/old_model.sql"
    assert by["old_off"]["path"] == "models/old_off.sql"
