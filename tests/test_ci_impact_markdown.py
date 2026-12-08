"""PR-comment markdown renders the core sections — the dual-renderer drift guard.

The page (HTML/JS) and this markdown builder format the same payload separately;
these tests assert the markdown keeps covering the key sections so it can't
silently drift out of sync with the page.
"""
from __future__ import annotations

import json
from pathlib import Path

import ci_impact as L
from ci_impact import report as R

FIX = Path(__file__).parent / "fixtures"


def test_markdown_core_sections():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    md = R._markdown_from_payload(payload)
    assert "RISK" in md.upper()
    assert "Build impact DAG" in md
    assert "```mermaid" in md
    assert "dim_department" in md
    assert "What changed" in md
    assert "### Checks" in md


def test_markdown_incremental_full_refresh_gate():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    payload["incremental_full_refresh_gate"] = {
        "triggered": True,
        "incremental_modified": ["int_web_order"],
        "consumer_downstream": ["exp_xsarus_web_article_line"],
        "exposures": [],
        "checklist": [
            "Confirm whether stored column **values/meaning** changed",
            "If yes: `dbt run --full-refresh -s <incremental_model>+`",
        ],
    }
    payload["risk"] = {
        "level": "medium",
        "reasons": [
            "Incremental model(s) changed — confirm full-refresh if "
            "values/meaning changed: int_web_order"
        ],
    }
    md = R._markdown_from_payload(payload)
    assert "Incremental full-refresh gate" in md
    assert "`int_web_order`" in md
    assert "`exp_xsarus_web_article_line`" in md
    assert "- [ ] Confirm whether stored column" in md


def test_incremental_gate_builder_detects_consumer_exports():
    from ci_impact.incremental_gate import build_incremental_full_refresh_gate

    gate = build_incremental_full_refresh_gate(
        [
            {
                "name": "int_web_order",
                "modified": True,
                "materialized": "incremental",
                "tags": [],
            },
            {
                "name": "exp_xsarus_web_article_line",
                "modified": False,
                "materialized": "table",
                "tags": ["xsarus"],
            },
        ],
        impact_models={"int_web_order", "exp_xsarus_web_article_line"},
        exposures=[{"name": "pbi_web", "label": "Web sales"}],
    )
    assert gate["triggered"] is True
    assert gate["incremental_modified"] == ["int_web_order"]
    assert "exp_xsarus_web_article_line" in gate["consumer_downstream"]
    assert "Web sales" in gate["exposures"]


def test_incremental_gate_reads_meta_consumers():
    """meta.consumers alone is enough — no exp_ prefix or package tag required."""
    from ci_impact.incremental_gate import (
        build_incremental_full_refresh_gate,
        is_consumer_export,
    )

    assert is_consumer_export(
        {"name": "agg_something_for_api", "tags": [], "consumers": ["vt_api"]}
    )
    assert not is_consumer_export({"name": "dim_item", "tags": [], "consumers": []})

    gate = build_incremental_full_refresh_gate(
        [
            {
                "name": "int_web_order",
                "modified": True,
                "materialized": "incremental",
                "tags": [],
                "consumers": [],
            },
            {
                "name": "agg_something_for_api",
                "modified": False,
                "materialized": "table",
                "tags": [],
                "consumers": ["vt_api"],
            },
        ],
        impact_models={"int_web_order", "agg_something_for_api"},
    )
    assert "agg_something_for_api" in gate["consumer_downstream"]


def test_markdown_ci_exclude_callout():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    payload["ci_excluded_modified"] = ["exp_thunderstock_sku_catalog"]
    payload["modified"] = ["exp_thunderstock_sku_catalog"]
    payload["models"] = [
        {
            "name": "exp_thunderstock_sku_catalog",
            "modified": True,
            "tags": ["ci_exclude"],
            "column_changes": {"added": [], "removed": []},
            "docglow": {},
            "column_edges": [],
        }
    ]
    payload["row_stats"] = [
        {
            "model": "exp_thunderstock_sku_catalog",
            "prod_rows": 3_000_000,
            "ci_rows": None,
            "delta": None,
        }
    ]
    md = R._markdown_from_payload(payload)
    assert "ci_exclude — not built in slim-CI" in md
    assert "no PR-built sample rows" in md
    assert "`exp_thunderstock_sku_catalog` — **`ci_exclude`** (skipped by slim-CI)" in md
    assert "`exp_thunderstock_sku_catalog` _(ci_exclude)_" in md


def test_markdown_renders_contract_and_exposures_when_present():
    # Synthetic payload HAS a breaking contract change + a Power BI exposure;
    # the markdown must surface both (the page does — guard the parity).
    payload = L.build_impact_payload(
        pr_number="999",
        baseline_manifest=FIX / "baseline.json",
        current_manifest=FIX / "current.json",
        pg_dsn=None,
        force=False,
    )
    md = R._markdown_from_payload(payload)
    assert "Contract breaking changes" in md
    assert "Power BI exposures" in md
    assert "without a check" in md  # untested-new-column warning


def _datadiff_payload() -> dict:
    payload = json.loads((FIX / "payload_sample.json").read_text())
    payload["datadiff"] = {
        "enabled": True,
        "skipped": [],
        "models": [
            {"model": "dim_department", "status": "identical", "rows_prod": 10, "rows_ci": 10,
             "rows_changed": 0, "rows_added": 0, "rows_removed": 0, "columns": []},
            {"model": "fct_sales", "status": "changed", "rows_prod": 1204331, "rows_ci": 1204340,
             "rows_changed": 12, "rows_added": 9, "rows_removed": 0, "sampled": {"keep_one_in": 4},
             "columns": [
                 {"name": "amt_net_revenue", "status": "changed", "changed_rows": 12,
                  "transitions": [{"old": "SECRET_OLD", "new": "SECRET_NEW", "rows": 12}]},
                 {"name": "store_code", "status": "same", "changed_rows": 0},
                 {"name": "is_return", "status": "added"},
             ],
             "rows": [{"key": "SECRET_KEY", "amt_net_revenue": "SECRET_ROW"}]},
            {"model": "int_broken", "status": "error", "error": "SECRET_ERROR (Key)=(42)",
             "rows_prod": None, "rows_ci": None, "columns": []},
        ],
    }
    return payload


def test_markdown_datadiff_table_counts_only():
    md = R._markdown_from_payload(_datadiff_payload())
    assert "### Data diff (prod → CI)" in md
    assert "**2** model(s) differ, **1** identical" in md
    assert "| `fct_sales` _(sample 1 in 4)_ | 1,204,331 → 1,204,340 | 12 | 9 | 0 | `amt_net_revenue` (12), +`is_return` |" in md
    assert "| `int_broken` | — → — | diff failed |" in md
    assert "<summary>Identical models</summary>" in md
    # The comment is outside the Entra login: no values from sample rows, transitions or errors.
    assert "SECRET" not in md


def test_markdown_datadiff_absent_when_disabled():
    payload = _datadiff_payload()
    payload["datadiff"]["enabled"] = False
    assert "Data diff" not in R._markdown_from_payload(payload)


def test_markdown_datadiff_caps_rows():
    payload = _datadiff_payload()
    payload["datadiff"]["models"] = [
        {"model": f"m{i:02d}", "status": "changed", "rows_prod": 1, "rows_ci": 1,
         "rows_changed": i, "rows_added": 0, "rows_removed": 0, "columns": []}
        for i in range(R.DATADIFF_ROW_CAP + 4)
    ]
    md = R._markdown_from_payload(payload)
    assert "… and 4 more on the CI impact page" in md
    assert "`m00`" not in md  # smallest diffs are the ones cut
