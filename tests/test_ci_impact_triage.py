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


def test_child_that_only_loses_a_column_under_a_new_column_only_parent_stays_from_the_pr():
    dd = {"models": [
        _m("p", origin="own", columns=[{"name": "x", "status": "added"}]),
        _m("c", parents=["p"], columns=[{"name": "y", "status": "removed"}]),
    ]}
    annotate_causes(dd)
    assert dd["models"][1]["cause"] == "pr"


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


def _payload(models, exposures=(), skipped=(), **kw):
    p = {"risk": {"level": "high", "reasons": ["x"]}, "models": [{"name": "fct"}], "removed_models": [],
         "untested_new_columns": [], "row_stats": [], "tests": {},
         "exposures": [dict(e) for e in exposures],
         "datadiff": {"enabled": True, "models": models, "skipped": list(skipped)}}
    p.update(kw)
    return p


def test_a_child_that_failed_to_build_is_never_noise():
    dd = {"models": [_m("fct", origin="own", columns=[{"name": "x", "status": "added"}]),
                     _m("agg", parents=["fct"], status="error")]}
    annotate_causes(dd)
    assert dd["models"][1]["cause"] == "pr"


def test_a_dropped_column_counts_as_a_value_change():
    p = _payload([_m("fct", origin="own", columns=[{"name": "x", "status": "removed"}])],
                 exposures=[{"name": "dash", "triggered_by": ["fct"]}])
    assert triage(p)["exposures"][0]["data_changed_by"] == ["fct"]


def test_exposure_on_a_model_the_diff_did_not_compare_stays_at_risk():
    p = _payload([_m("fct", origin="own", rows_changed=0)],
                 exposures=[{"name": "big", "triggered_by": ["big_model"]}, {"name": "same", "triggered_by": ["quiet"]}],
                 skipped=[{"model": "quiet", "parents": ["fct"], "reason": "no parent changed"}])
    out = {x["name"]: x["data_changed_by"] for x in triage(p)["exposures"]}
    assert out["big"] == ["big_model"] and out["same"] == []


def test_contract_break_keeps_the_exposure_visible():
    p = _payload([_m("fct", origin="own")], exposures=[{"name": "dash", "triggered_by": ["fct"]}])
    p["models"] = [{"name": "fct", "contract_changes": {"breaking": ["x"]}}]
    assert triage(p)["exposures"][0]["data_changed_by"] == ["fct"]


def test_ci_sample_alone_makes_the_build_partial_for_causes_and_checks():
    p = _payload([_m("fct", origin="own", columns=[{"name": "x", "status": "added"}]), _m("agg", parents=["fct"], rows_changed=4)],
                 ci_sample={"start": "2026-01-01", "end": None},
                 tests={"have_status": True, "tests": [{"name": "recency_x", "status": "fail"}]})
    out = triage(p)
    assert out["datadiff"]["partial"] is True
    assert "part of the data" in out["datadiff"]["models"][1]["cause_note"]
    assert out["tests"]["partial_only"] == 1 and out["tests"]["failed"] == 0


def test_a_full_build_names_newer_data_and_keeps_row_count_stats_in_the_risk():
    p = _payload([_m("fct", origin="own", columns=[{"name": "x", "status": "added"}]), _m("agg", parents=["fct"], rows_changed=4)])
    out = triage(p)
    assert out["datadiff"]["partial"] is False
    assert "newer source data" in out["datadiff"]["models"][1]["cause_note"]


def test_an_error_check_on_a_row_count_stays_failed_on_a_partial_build():
    tests = {"have_status": True, "tests": [{"name": "recency_x", "status": "error"}, {"name": "recency_y", "status": "warn"}]}
    classify_tests(tests, partial=True)
    assert tests["failed"] == 1 and tests["partial_only"] == 1


def test_pr_comment_and_index_summary_share_the_page_verdict():
    from ci_impact import report as R, publish as P
    p = _payload([_m("fct", origin="own", columns=[{"name": "x", "status": "added"}], rows_prod_only=5),
                  _m("agg", parents=["fct"], rows_changed=4)],
                 exposures=[{"name": "dash", "triggered_by": ["agg"]}],
                 tests={"have_status": True, "tests": [{"name": "relationships_a_b", "status": "warn"}], "failed": 9},
                 pr_number="1", modified=["fct"], impact_models=["fct", "agg"])
    p["ci_page_url"] = p["lineage_subgraph_url"] = "u"
    p["ci_schema_prefix"] = "dbt_ci_1"
    before = {k: p[k] for k in ("risk", "tests")}
    md = R._markdown_from_payload(p)
    assert "HIGH RISK" not in md and "LOW RISK" in md and "9 failed" not in md
    assert "risico low" in P.tldr(p) and "0 rijen verschillen" in P.tldr(p)
    assert p["risk"] == before["risk"] and p["tests"]["failed"] == 9  # stored payload untouched


def test_row_count_delta_counts_on_a_full_build_but_not_on_a_partial_one():
    stat = {"model": "fct", "prod_rows": 100, "ci_rows": 1, "delta": -99}
    full = triage(_payload([_m("fct", origin="own")], row_stats=[stat]))
    part = triage(_payload([_m("fct", origin="own")], row_stats=[stat], ci_sample={"start": "2026-01-01"}))
    assert any("Row count" in r for r in full["risk"]["reasons"])
    assert not any("Row count" in r for r in part["risk"]["reasons"])
