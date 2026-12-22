"""Typed shapes for the CI-impact payload — the contract between
``build_impact_payload`` (producer) and its consumers (the static page JS, the
PR-comment markdown builder, and the local enrich scripts).

These are documentation/IDE aids only; ``total=False`` is used liberally because
the producer omits blocks when a stage is skipped (no PG, no run_results, etc.).
"""
from __future__ import annotations

from typing import Any, TypedDict


class ColumnChanges(TypedDict, total=False):
    added: list[str]
    removed: list[str]
    new_model: bool


class ContractBreaking(TypedDict, total=False):
    column: str
    kind: str  # "removed" | "type_changed"
    from_: str | None
    to: str | None


class ContractChanges(TypedDict, total=False):
    enforced: bool
    breaking: list[ContractBreaking]
    added: list[str]


class BuildStatus(TypedDict, total=False):
    status: str  # "success" | "error" | ...
    message: str | None
    execution_time: float | None


class ColumnEdge(TypedDict, total=False):
    output_column: str
    source_table: str
    source_column: str
    transformation: str


class DocglowUrls(TypedDict, total=False):
    overview: str
    lineage: str
    sql: str


class ModelEntry(TypedDict, total=False):
    name: str
    unique_id: str | None
    modified: bool
    in_closure: bool
    materialized: str | None
    tags: list[str]
    consumers: list[str]  # meta.consumers — vt_api / vt_exports / vt_powerbi
    parent_models: list[str]
    docglow: DocglowUrls
    column_changes: ColumnChanges | None
    contract_changes: ContractChanges | None
    build: BuildStatus | None
    sql_diff: str | None
    column_edges: list[ColumnEdge]


class TestEntry(TypedDict, total=False):
    name: str
    models: list[str]
    column: str | None
    status: str | None
    failures: int | None
    message: str | None


class TestsBlock(TypedDict, total=False):
    total: int
    have_status: bool
    passed: int | None
    failed: int | None
    tests: list[TestEntry]


class RiskBlock(TypedDict):
    level: str  # "high" | "medium" | "low"
    reasons: list[str]


class RowStat(TypedDict, total=False):
    model: str
    role: str
    prod_rows: int | None
    ci_rows: int | None
    delta: int | None
    ci_schema: str | None
    prod_schema: str | None
    prod_note: str


class Exposure(TypedDict, total=False):
    name: str
    label: str
    type: str
    url: str | None
    maturity: Any
    triggered_by: list[str]


class RemovedModel(TypedDict, total=False):
    name: str
    former_children: list[str]
    path: str
    was_disabled: bool
    now_disabled: bool


class UntestedColumns(TypedDict, total=False):
    model: str
    columns: list[str]


class ImpactPayload(TypedDict, total=False):
    pr_number: str
    pr_url: str
    worktree: str | None
    branch: str | None
    commit_sha: str | None
    generated_at: str
    ci_schema_prefix: str
    labels: dict[str, Any]
    risk: RiskBlock
    modified: list[str]
    modified_tests: list[str]
    removed_tests: list[str]
    ci_excluded_modified: list[str]
    impact_models: list[str]
    dag_models: list[str]
    removed_models: list[RemovedModel]
    exposures: list[Exposure]
    untested_new_columns: list[UntestedColumns]
    model_edges: list[dict[str, str]]
    models: list[ModelEntry]
    tests: TestsBlock
    row_stats: list[RowStat]
    stats_error: str | None
    docglow_base_url: str
    ci_page_url: str
    lineage_subgraph_url: str
    primary_lineage_url: str
    pilot_tag: str
    pilot_only: bool
    incremental_full_refresh_gate: dict[str, Any]
    test_diffs: dict[str, Any] | None
    datadiff: dict[str, Any] | None
