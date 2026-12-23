"""Cascade summary in prod-slim / slim-CI build-impact logs."""
from __future__ import annotations

from ci_impact.dag_log import (
    modified_roots,
    render_cascade_section,
    render_summary,
    summarize_model_group,
)


def _subgraph(**overrides):
    base = {
        "modified": ["stg_erp__item", "stg_erp__item_component", "exp_item_series"],
        "downstream": [
            "dim_item",
            "dim_item_series",
            "dim_sku",
            "int_sales_value_entry",
            "fct_sales_value_entry",
            "agg_sales_txn_line_by_document",
        ],
        "upstream": ["dim_brand"],
        "dag_models": [],
        "edges": [
            {"from": "stg_erp__item", "to": "dim_item"},
            {"from": "stg_erp__item", "to": "dim_sku"},
            {"from": "dim_item", "to": "int_sales_value_entry"},
            {"from": "int_sales_value_entry", "to": "fct_sales_value_entry"},
            {"from": "fct_sales_txn_line", "to": "agg_sales_txn_line_by_document"},
            {"from": "stg_erp__item_component", "to": "dim_item_series"},
            {"from": "dim_item_series", "to": "exp_item_series"},
            {"from": "stg_erp__item", "to": "exp_item_series"},
            {"from": "dim_brand", "to": "exp_item_series"},
        ],
        "scope": "incremental",
    }
    base["dag_models"] = sorted(
        set(base["modified"])
        | set(base["downstream"])
        | set(base["upstream"])
    )
    base.update(overrides)
    return base


def test_modified_roots_excludes_downstream_edits():
    sg = _subgraph()
    assert modified_roots(set(sg["modified"]), sg["edges"]) == [
        "stg_erp__item_component",
        "stg_erp__item",
    ]


def test_summarize_model_group_collapses_large_layers():
    names = [f"int_sales_chain_{i}" for i in range(6)]
    assert "int_* (6)" in summarize_model_group(names)


def test_render_cascade_section_shows_root_spines():
    text = render_cascade_section(_subgraph())
    assert "Why downstream models rebuild:" in text
    assert text.index("stg_erp__item ★") < text.index("stg_erp__item_component ★")
    assert "dim_item" in text
    assert "dim_item_series" in text


def test_render_summary_leads_with_cascades_not_flat_downstream():
    text = render_summary(_subgraph(), title="prod-slim build impact")
    cascade_pos = text.index("Why downstream models rebuild:")
    modified_table_pos = text.index("| section ")
    assert cascade_pos < modified_table_pos
    assert "also edited (downstream of ★ roots)" in text
    assert "exp_item_series" in text
    assert "downstream (rebuild inherits from cascades above)" in text
