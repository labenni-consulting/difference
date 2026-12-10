"""Triage: which differences come from the PR, which checks really failed, what the risk is."""
from __future__ import annotations

from ci_impact.triage import annotate_causes, classify_tests, triage


def _m(name, origin="inherited", parents=(), **kw):
    base = {"model": name, "origin": origin, "inherited_from": list(parents), "status": "changed",
            "rows_changed": 0, "rows_added": 0, "rows_removed": 0, "rows_prod_only": 0, "columns": []}
    base.update(kw)
    return base


def test_child_of_a_new_column_only_parent_is_not_from_the_pr():
    dd = {"models": [
        _m("fct", origin="own", columns=[{"name": "x", "status": "added"}], rows_prod_only=10),
        _m("agg", parents=["fct"], rows_changed=5),
        _m("dim", parents=["agg", "fct"], rows_changed=2),
    ]}
    annotate_causes(dd)
    causes = {m["model"]: m["cause"] for m in dd["models"]}
    assert causes == {"fct": "pr", "agg": "not_pr", "dim": "not_pr"}
    assert "part of the data" in dd["models"][1]["cause_note"] and "fct" in dd["models"][1]["cause_note"]


def test_child_of_a_parent_whose_values_changed_stays_from_the_pr():
    dd = {"models": [_m("fct", origin="own", rows_changed=3), _m("agg", parents=["fct"], rows_changed=5)]}
    annotate_causes(dd)
    assert [m["cause"] for m in dd["models"]] == ["pr", "pr"]


def test_checks_split_into_failed_warn_not_run_and_partial_only():
    tests = {"have_status": True, "tests": [
        {"name": "not_null_fct_x", "status": "pass"},
        {"name": "unique_fct_id", "status": "fail"},
        {"name": "relationships_agg_customer", "status": "warn"},
        {"name": "dbt_expectations_expect_table_row_count_to_be_between_exp_a_1000000", "status": "warn"},
        {"name": "assert_header", "status": None},
    ]}
    classify_tests(tests, partial=True)
    assert {k: tests[k] for k in ("passed", "failed", "warn", "not_run", "partial_only")} == \
        {"passed": 1, "failed": 1, "warn": 1, "not_run": 1, "partial_only": 1}
    full = {"have_status": True, "tests": [{"name": "dbt_expectations_expect_table_row_count_to_be_between_e", "status": "fail"}]}
    classify_tests(full, partial=False)
    assert full["failed"] == 1  # on a full build a row-count failure is real


def test_risk_drops_when_the_only_failures_are_noise():
    payload = {
        "risk": {"level": "high", "reasons": ["9 check(s) failed"]},
        "models": [{"name": "fct"}], "removed_models": [], "untested_new_columns": [], "row_stats": [],
        "tests": {"have_status": True, "tests": [{"name": "relationships_a_b", "status": "warn"}]},
        "exposures": [{"name": "dash", "triggered_by": ["agg"]}],
        "datadiff": {"enabled": True, "models": [
            _m("fct", origin="own", columns=[{"name": "x", "status": "added"}], rows_prod_only=5),
            _m("agg", parents=["fct"], rows_changed=4)]},
    }
    out = triage(payload)
    assert out["risk"]["level"] == "low"
    assert out["exposures"][0]["data_changed_by"] == []
