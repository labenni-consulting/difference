"""Composition root for the CI-impact payload.

Assembles the impact payload from the cohesive helper modules and re-exports
their public functions so sibling modules (report, parity, enrich_*) can import
everything from ``ci_impact.payload`` in one place.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from .labels import CI_EXCLUDE_TAG, ROW_DELTA_RISK_THRESHOLD, payload_labels
from .types import ImpactPayload, RiskBlock
from .incremental_gate import build_incremental_full_refresh_gate

from .manifest import (
    load_manifest, model_nodes, child_map, checksum_by_name, directly_modified,
    directly_modified_tests, models_under_removed_tests, models_under_tests,
    removed_tests, test_display_name_of, disabled_nodes, test_entry_of, _disabled_root_tests,
    closure, node_tags, node_consumers, project_pii, unique_id_for_model,
    model_edges_in_dag, parent_models_in_dag, materialized_for_model, _node_by_name,
)
from .warehouse import (
    pg_schema_table, relation_exists, row_count, build_row_stats,
)
from .analysis import (
    column_lineage_for_model, column_changes_for_model, tests_for_closure,
    contract_changes_for_model, removed_models, exposures_impact, tested_columns,
    build_status_from_run_results, git_diff_for_path, _ref_names,
    current_branch, current_commit_sha, current_worktree,
)
from .urls import (
    ci_page_url, docglow_base_url, model_docglow_urls, lineage_subgraph_url,
)

CONFIG_PATH = Path(__file__).resolve().parent.parent / "pr_impact_config.yml"


def _find_config_path() -> Path | None:
    if env := os.environ.get("CI_IMPACT_CONFIG"):
        p = Path(env)
        if p.exists():
            return p
    root = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())
    for candidate in (
        root / "scripts" / "ci" / "pr_impact_config.yml",
        root / "pr_impact_config.yml",
        CONFIG_PATH,
    ):
        if candidate.exists():
            return candidate
    return None


def load_config() -> dict[str, Any]:
    path = _find_config_path()
    if path is not None:
        return yaml.safe_load(path.read_text()) or {}
    return {}


def risk_verdict(
    *,
    models_payload: list[dict[str, Any]],
    tests_payload: dict[str, Any],
    removed: list[dict[str, Any]],
    exposures: list[dict[str, Any]],
    untested_new: list[dict[str, Any]],
    row_stats: list[dict[str, Any]],
    incremental_gate: dict[str, Any] | None = None,
) -> RiskBlock:
    """Synthesize the strongest impact signals into one triage badge."""
    reasons: list[str] = []
    level = "low"
    breaking_models = [
        m["name"]
        for m in models_payload
        if (m.get("contract_changes") or {}).get("enforced")
        and (m.get("contract_changes") or {}).get("breaking")
    ]
    if breaking_models:
        level = "high"
        reasons.append("Breaking contract change on " + ", ".join(breaking_models))
    build_errors = [
        m["name"]
        for m in models_payload
        if (m.get("build") or {}).get("status") in ("error", "fail")
    ]
    if build_errors:
        level = "high"
        reasons.append("CI build failed: " + ", ".join(build_errors))
    if tests_payload.get("have_status") and tests_payload.get("failed"):
        level = "high"
        reasons.append(f"{tests_payload['failed']} check(s) failed")
    built = [r["name"] for r in removed if not r.get("was_disabled")]
    if built:
        level = "high"
        reasons.append("Removed model(s): " + ", ".join(built))
    off = [r["name"] for r in removed if r.get("was_disabled")]
    if off:
        reasons.append("Removed model(s) that were already switched off: " + ", ".join(off))
    if exposures:
        level = "medium" if level == "low" else level
        reasons.append(f"{len(exposures)} Power BI exposure(s) downstream")
    if untested_new:
        level = "medium" if level == "low" else level
        cols = ", ".join(f"{u['model']}.{c}" for u in untested_new for c in u["columns"])
        reasons.append("New column(s) without checks: " + cols)
    for rs in row_stats:
        d, pn = rs.get("delta"), rs.get("prod_rows")
        if d is not None and pn and abs(d) / pn > ROW_DELTA_RISK_THRESHOLD:
            level = "medium" if level == "low" else level
            reasons.append(f"Row count Δ >10% on {rs['model']}")
            break
    gate = incremental_gate or {}
    if gate.get("triggered"):
        level = "medium" if level == "low" else level
        incr = ", ".join(gate.get("incremental_modified") or [])
        reason = (
            "Incremental model(s) changed — confirm full-refresh if "
            f"values/meaning changed: {incr}"
        )
        consumers = gate.get("consumer_downstream") or []
        if consumers:
            shown = ", ".join(consumers[:8])
            if len(consumers) > 8:
                shown += ", …"
            reason += f" (consumer exports in impact: {shown})"
        reasons.append(reason)
    return {"level": level, "reasons": reasons or ["No high-risk signals detected."]}


def _build_test_diffs(
    *,
    modified_tests: set[str],
    tests_manifest: Path | None,
    current: dict[str, Any],
    prod_baseline: dict[str, Any],
    cfg: dict[str, Any],
    pg_dsn: str | None,
    duckdb_path: str | Path | None,
    prod_duckdb_path: str | Path | None,
    base_ref: str,
    root: str,
    modified_models: set[str] | None = None,
    base_test_uids: set[str] | None = None,
) -> dict[str, Any] | None:
    """Result diff per changed test; ``None`` when the PR changes no test."""
    if not modified_tests:
        return None
    try:
        from .testdiff import build as build_testdiff

        manifest = json.loads(Path(tests_manifest).read_text()) if tests_manifest and Path(tests_manifest).exists() else None
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": str(exc), "tests": []}
    if manifest is None:
        return {"enabled": False, "reason": "no compiled tests manifest (--tests-manifest)", "tests": []}
    return build_testdiff(
        test_uids=sorted(modified_tests),
        tests_manifest=manifest,
        current=current,
        prod_baseline=prod_baseline,
        cfg=cfg,
        dsn=pg_dsn,
        duckdb_path=Path(duckdb_path) if duckdb_path else None,
        prod_duckdb_path=Path(prod_duckdb_path) if prod_duckdb_path else None,
        sql_diff_for=lambda path: git_diff_for_path(path, base_ref, root),
        modified_models=modified_models,
        base_test_uids=base_test_uids,
    )


def _baseline_model_tags(baseline: dict[str, Any], name: str) -> set[str]:
    """Tags of a baseline model by name, also when it was switched off (``disabled``)."""
    out: set[str] = set()
    nodes = [*model_nodes(baseline).values(), *disabled_nodes(baseline, ("model.",)).values()]
    for n in nodes:
        if n.get("name") == name:
            out |= set(n.get("tags") or []) | set((n.get("config") or {}).get("tags") or [])
    return out


def _models_read_in_baseline(baseline: dict[str, Any], test_uid: str) -> set[str]:
    """Names of the models a baseline test read, by dependency, by ref (switched-off tests
    have no dependencies) or by unit-test ``model`` field."""
    entry = test_entry_of(baseline, test_uid)
    name_by_uid = {
        uid: n.get("name")
        for uid, n in {
            **model_nodes(baseline), **disabled_nodes(baseline, ("model.",))
        }.items()
    }
    names = {name_by_uid.get(d) for d in (entry.get("depends_on") or {}).get("nodes", [])}
    names |= _ref_names(entry)
    if isinstance(entry.get("model"), str):
        names.add(entry["model"])
    return {n for n in names if n}


def _removal_opens_page(
    baseline: dict[str, Any],
    removed: list[dict[str, Any]],
    gone_tests: set[str],
    pilot_tag: str,
) -> bool:
    """Whether a removal lets a PR through the pilot gate: only when a removed model, or a
    model a removed test read, carried the pilot tag in the baseline."""
    names = {r["name"] for r in removed}
    for uid in gone_tests:
        names |= _models_read_in_baseline(baseline, uid)
    return any(pilot_tag in _baseline_model_tags(baseline, n) for n in names)


def build_impact_payload(
    *,
    pr_number: str,
    baseline_manifest: Path,
    current_manifest: Path,
    pg_dsn: str | None,
    force: bool,
    run_results_path: Path | None = None,
    prod_baseline_manifest: Path | None = None,
    duckdb_path: str | Path | None = None,
    prod_duckdb_path: str | Path | None = None,
    tests_manifest: Path | None = None,
) -> ImpactPayload | None:
    cfg = load_config()
    pilot_tag = cfg.get("pilot_tag", "pr_impact_pilot")
    pilot_only = cfg.get("pilot_only", False)
    max_depth = int(cfg.get("max_downstream_depth", 6))

    baseline = load_manifest(baseline_manifest)
    current = load_manifest(current_manifest)
    # The diff baseline (baseline_manifest) is the main-HEAD manifest — generated by
    # `dbt parse`, so its relation_names point at a parse-only placeholder schema
    # (dbt_ci_parse_only_*), NOT dbt_prod_*. That is fine for the "what changed"
    # diff (checksums/columns) but useless for parity, which must resolve the PROD
    # relation to compare prod-vs-CI. Use a real prod baseline for parity's prod
    # side when supplied; otherwise fall back to the diff baseline (back-compat).
    prod_baseline = (
        load_manifest(prod_baseline_manifest) if prod_baseline_manifest else baseline
    )

    modified = directly_modified(baseline, current)
    modified_tests = directly_modified_tests(baseline, current)
    # Exposures follow the model closure of the edited models only; models that
    # are in the impact view just because a changed test reads them add none.
    closure_models: set[str] = set()
    gone_tests = removed_tests(baseline, current)
    # A test that was already switched off never ran, so it pulls no model into the view;
    # it is still listed (and opens a page) as removed.
    live_gone_tests = gone_tests - set(_disabled_root_tests(baseline))
    under_tests = models_under_tests(current, modified_tests) | models_under_removed_tests(
        baseline, current, live_gone_tests
    )
    # Deleting a model or test is worth a page even when nothing else changed.
    removed = removed_models(baseline, current)
    removes_something = bool(removed or gone_tests)
    if modified:
        closure_models = closure(current, modified, max_depth)
        impact_models = closure_models | under_tests
    else:
        # A test-only PR changes no data: the impact view is the models the
        # changed tests read, with their test results; no downstream closure.
        impact_models = under_tests
        if not impact_models and not removes_something:
            return None

    if pilot_only and not force:
        tagged = {m for m in impact_models if pilot_tag in node_tags(current, m)}
        if not tagged and not _removal_opens_page(
            baseline, removed, gone_tests, pilot_tag
        ):
            return None
        if modified:
            # Seed from tagged models of the model closure only: a tagged model in
            # the view just because a changed test reads it must not fan out.
            tagged_closure = tagged & closure_models
            seed = (tagged_closure & modified) or tagged_closure
            closure_models = closure(current, seed, max_depth) if seed else set()
            impact_models = closure_models | (under_tests & tagged)
        else:
            impact_models = tagged
        modified_tests = {
            uid for uid in modified_tests if models_under_tests(current, {uid}) & impact_models
        }

    # Impact view: modified + downstream closure, plus the models read by changed
    # tests; no upstream parents.
    dag_models = set(impact_models)
    prod_prefix = cfg.get("prod_schema_prefix", "dbt_prod")
    ci_prefix = cfg.get("ci_schema_prefix_template", "dbt_ci_{pr_number}").format(
        pr_number=pr_number
    )

    row_stats: list[dict[str, Any]] = []
    stats_error: str | None = None
    if pg_dsn:
        row_stats, stats_error = build_row_stats(
            # Resolve the PROD relation from the real prod baseline, not the
            # parse-only main-manifest diff baseline (whose relation_names point
            # at dbt_ci_parse_only_*). Same fix as parity — otherwise prod rows
            # and the Δ are blank for existing models.
            baseline=prod_baseline,
            current=current,
            dag_models=dag_models,
            impact_models=impact_models,
            modified=modified,
            prod_prefix=prod_prefix,
            ci_prefix=ci_prefix,
            pg_dsn=pg_dsn,
        )

    run_results: dict[str, Any] | None = None
    if run_results_path and run_results_path.exists():
        try:
            run_results = json.loads(run_results_path.read_text())
        except Exception:  # noqa: BLE001
            run_results = None
    build_status = build_status_from_run_results(run_results)
    tested = tested_columns(current)
    base_ref = cfg.get("git_base_ref", "origin/main")
    root = os.environ.get("CI_IMPACT_ROOT") or str(Path(current_manifest).resolve().parent.parent)

    models_payload: list[dict[str, Any]] = []
    untested_new: list[dict[str, Any]] = []
    for name in sorted(dag_models):
        uid = unique_id_for_model(current, name)
        in_closure = name in impact_models
        is_modified = name in modified
        col_changes = (
            column_changes_for_model(baseline, current, name) if is_modified else None
        )
        contract = (
            contract_changes_for_model(baseline, current, name)
            if is_modified
            else None
        )
        diff_path = (_node_by_name(current, name) or {}).get("original_file_path")
        if is_modified and col_changes and col_changes.get("added"):
            missing = [c for c in col_changes["added"] if (name, c) not in tested]
            if missing:
                untested_new.append({"model": name, "columns": missing})
        models_payload.append(
            {
                "name": name,
                "unique_id": uid,
                "path": diff_path,
                "modified": is_modified,
                "in_closure": in_closure,
                "materialized": materialized_for_model(current, name),
                "tags": sorted(node_tags(current, name)),
                "consumers": node_consumers(current, name),
                "parent_models": parent_models_in_dag(current, name, dag_models),
                "docglow": model_docglow_urls(cfg, current, name, pr_number),
                "column_changes": col_changes,
                "contract_changes": contract,
                "build": build_status.get(name),
                "sql_diff": git_diff_for_path(diff_path, base_ref, root)
                if is_modified
                else None,
                "column_edges": column_lineage_for_model(current, name)
                if (in_closure or is_modified)
                else [],
            }
        )

    tests_payload = tests_for_closure(current, impact_models | modified, run_results)
    exposures = exposures_impact(current, modified | closure_models)
    incremental_gate = build_incremental_full_refresh_gate(
        models_payload,
        impact_models=closure_models | modified,
        exposures=exposures,
    )

    base = docglow_base_url(cfg, pr_number)

    # docglow's pinned-subgraph explorer is layered-only; its DAG toggle lives on
    # the per-model lineage view. Point the embedded impact view at the per-model
    # DAG of the downstream-most changed model (the impact endpoint) so it renders
    # as a focused topological graph rather than swimlanes.
    primary_candidates = sorted(modified & impact_models) or sorted(
        modified & dag_models
    )
    primary_lineage_url = lineage_subgraph_url(cfg, current, dag_models, pr_number)
    if primary_candidates:
        primary_urls = model_docglow_urls(cfg, current, primary_candidates[0], pr_number)
        primary_lineage_url = primary_urls.get("lineage", primary_lineage_url)

    adapter_type = (current.get("metadata") or {}).get("adapter_type")
    resolved_duckdb = duckdb_path or (
        os.environ.get("DBT_DUCKDB_PATH") if adapter_type == "duckdb" else None
    )
    resolved_prod_duckdb = prod_duckdb_path or os.environ.get("DBT_DUCKDB_PROD_CACHE_PATH")

    datadiff_payload: dict[str, Any] | None = None
    if pg_dsn or (resolved_duckdb and Path(resolved_duckdb).exists()):
        try:
            from .enrich_datadiff import build as build_datadiff

            datadiff_payload = build_datadiff(
                {
                    "dag_models": sorted(dag_models),
                    "model_edges": model_edges_in_dag(current, dag_models),
                    "modified": sorted(modified & dag_models),
                    "models": models_payload,
                },
                pr=pr_number,
                baseline=prod_baseline,
                current=current,
                dsn=pg_dsn,
                duckdb_path=resolved_duckdb,
                prod_duckdb_path=resolved_prod_duckdb,
            )
        except Exception as exc:  # noqa: BLE001
            datadiff_payload = {"enabled": False, "reason": str(exc), "models": [], "skipped": []}

    test_diffs = _build_test_diffs(
        modified_tests=modified_tests,
        tests_manifest=tests_manifest,
        current=current,
        prod_baseline=prod_baseline,
        cfg=cfg,
        pg_dsn=pg_dsn,
        duckdb_path=resolved_duckdb,
        prod_duckdb_path=resolved_prod_duckdb,
        base_ref=base_ref,
        root=root,
        modified_models={
            uid for uid, n in current.get("nodes", {}).items() if uid.startswith("model.") and n.get("name") in modified
        },
        base_test_uids={u for u in baseline.get("nodes", {}) if u.startswith("test.")},
    )

    risk = risk_verdict(
        models_payload=models_payload,
        tests_payload=tests_payload,
        removed=removed,
        exposures=exposures,
        untested_new=untested_new,
        row_stats=row_stats,
        incremental_gate=incremental_gate,
    )

    repo = os.environ.get("GITHUB_REPOSITORY") or cfg.get(
        "github_repo", ""
    )

    modified_in_dag = sorted(modified & dag_models)
    ci_excluded_modified = sorted(
        m["name"]
        for m in models_payload
        if m.get("modified") and CI_EXCLUDE_TAG in (m.get("tags") or [])
    )

    return {
        "pr_number": pr_number,
        "pr_url": f"https://github.com/{repo}/pull/{pr_number}",
        "worktree": current_worktree(root),
        "branch": current_branch(root),
        "commit_sha": current_commit_sha(root),
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "ci_schema_prefix": ci_prefix,
        "labels": payload_labels(),
        "risk": risk,
        "modified": modified_in_dag,
        "modified_tests": sorted(test_display_name_of(current, uid) for uid in modified_tests),
        "removed_tests": sorted(test_display_name_of(baseline, uid) for uid in gone_tests),
        "ci_excluded_modified": ci_excluded_modified,
        # Window of event_time data the CI build holds (dbt --sample), when the caller passes it.
        "ci_sample": ({"start": os.environ.get("CI_SAMPLE_START"), "end": os.environ.get("CI_SAMPLE_END")}
                      if os.environ.get("CI_SAMPLE_START") or os.environ.get("CI_SAMPLE_END") else None),
        # What the PR comment must not show values of; a mark the PR drops still counts on prod.
        "pii": project_pii(current, prod_baseline),
        "impact_models": sorted(impact_models),
        "dag_models": sorted(dag_models),
        "removed_models": removed,
        "exposures": exposures,
        "untested_new_columns": untested_new,
        "model_edges": model_edges_in_dag(current, dag_models),
        "models": models_payload,
        "tests": tests_payload,
        "row_stats": row_stats,
        "stats_error": stats_error,
        "docglow_base_url": base,
        "ci_page_url": ci_page_url(cfg, pr_number, base),
        "lineage_subgraph_url": lineage_subgraph_url(cfg, current, dag_models, pr_number),
        "primary_lineage_url": primary_lineage_url,
        "pilot_tag": pilot_tag,
        "pilot_only": pilot_only,
        "datadiff": datadiff_payload,
        "test_diffs": test_diffs,
        "incremental_full_refresh_gate": incremental_gate,
    }
