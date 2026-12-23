"""Mermaid DAG embedded in slim-CI impact PR comments."""
from __future__ import annotations

from ci_impact.dag_log import (
    PR_COMMENT_DAG_MAX_NODES,
    render_mermaid,
    render_pr_comment_dag,
    subgraph_from_payload,
)


def _payload(**overrides):
    base = {
        "pr_number": "640",
        "ci_page_url": "https://example.test/ci/overview?pr=640",
        "modified": ["agg_sales_txn_line_by_document"],
        "impact_models": [
            "fct_sales_txn_line",
            "agg_sales_txn_line_by_document",
        ],
        "dag_models": [
            "fct_sales_txn_line",
            "agg_sales_txn_line_by_document",
        ],
        "model_edges": [
            {
                "from": "fct_sales_txn_line",
                "to": "agg_sales_txn_line_by_document",
            }
        ],
    }
    base.update(overrides)
    return base


def test_subgraph_from_payload_splits_modified_and_downstream():
    payload = _payload(
        modified=["dim_sku"],
        impact_models=["dim_sku", "exp_sku_catalog"],
        dag_models=["dim_sku", "exp_sku_catalog"],
        model_edges=[{"from": "dim_sku", "to": "exp_sku_catalog"}],
    )
    subgraph = subgraph_from_payload(payload)
    assert subgraph["modified"] == ["dim_sku"]
    assert subgraph["downstream"] == ["exp_sku_catalog"]


def test_subgraph_from_payload_excludes_upstream_not_in_closure():
    payload = _payload(
        modified=["dim_sku"],
        impact_models=["dim_sku", "exp_sku_catalog"],
        dag_models=["stg_erp__item", "dim_sku", "exp_sku_catalog"],
        model_edges=[
            {"from": "stg_erp__item", "to": "dim_sku"},
            {"from": "dim_sku", "to": "exp_sku_catalog"},
        ],
    )
    subgraph = subgraph_from_payload(payload)
    assert subgraph["dag_models"] == ["dim_sku", "exp_sku_catalog"]
    assert subgraph["edges"] == [
        {"from": "dim_sku", "to": "exp_sku_catalog"},
    ]


def test_render_pr_comment_dag_includes_modified_and_downstream_nodes():
    md = render_pr_comment_dag(_payload())
    assert "### Build impact DAG" in md
    assert "```mermaid" in md
    assert "agg_sales_txn_line_by_document ★" in md
    assert "fct_sales_txn_line" in md
    assert "classDef modified" in md
    assert "classDef downstream" in md


def test_render_pr_comment_dag_uses_layer_pipeline_when_graph_is_large():
    models = [f"int_chain_{i}" for i in range(PR_COMMENT_DAG_MAX_NODES + 5)]
    payload = _payload(
        modified=["stg_erp__item"],
        impact_models=models,
        dag_models=models,
        model_edges=[],
    )
    md = render_pr_comment_dag(payload)
    assert "intermediate (" in md
    assert "open interactive graph" in md


def test_render_mermaid_focus_false_keeps_downstream():
    subgraph = {
        "modified": ["dim_sku"],
        "downstream": ["exp_sku_catalog"],
        "upstream": [],
        "dag_models": ["dim_sku", "exp_sku_catalog"],
        "edges": [{"from": "dim_sku", "to": "exp_sku_catalog"}],
        "scope": "incremental",
    }
    md = render_mermaid(subgraph, focus=False)
    assert "exp_sku_catalog" in md
    assert "classDef downstream" in md
