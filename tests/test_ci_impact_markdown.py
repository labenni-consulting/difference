"""PR-comment markdown renders the core sections — the dual-renderer drift guard.

The page (HTML/JS) and this markdown builder format the same payload separately;
these tests assert the markdown keeps covering the key sections so it can't
silently drift out of sync with the page.
"""
from __future__ import annotations

import json
from pathlib import Path

import ci_impact as L
from ci_impact import dag_log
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


def test_mermaid_classdefs_set_dark_text():
    """Light node fills need dark text: GitHub dark mode would draw light text on them."""
    subgraph = {
        "modified": ["a"],
        "downstream": ["c"],
        "dag_models": ["b", "a", "c"],
        "edges": [{"from": "b", "to": "a"}, {"from": "a", "to": "c"}],
    }
    mermaid = dag_log.render_mermaid(subgraph)
    classdefs = [ln for ln in mermaid.splitlines() if ln.strip().startswith("classDef")]
    assert len(classdefs) == 3
    assert all("color:#1b2a41" in ln for ln in classdefs)
