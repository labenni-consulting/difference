#!/usr/bin/env python3
"""Refresh row_stats (and DAG edges) in ci_impact.json from live PostgreSQL."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())

from .payload import (
    build_row_stats,
    load_config,
    load_manifest,
    model_edges_in_dag,
)


def pg_dsn_from_env() -> str | None:
    pg_dsn = os.environ.get("PR_IMPACT_PG_DSN")
    if pg_dsn:
        return pg_dsn
    if not os.environ.get("DBT_PASSWORD_PRD"):
        return None
    host = os.environ.get("DBT_PG_HOST")
    dbname = os.environ.get("DBT_PG_DBNAME")
    if not host or not dbname:
        return None
    user = os.environ.get("DBT_PG_USER", "dbt")
    return (
        f"host={host} port=5432 dbname={dbname} "
        f"sslmode=require user={user} password={os.environ['DBT_PASSWORD_PRD']}"
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument(
        "--baseline-manifest",
        type=Path,
        default=ROOT / "target/prev_state/manifest.json",
    )
    parser.add_argument(
        "--current-manifest",
        type=Path,
        default=ROOT / "target/manifest.json",
    )
    parser.add_argument("--in-place", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    payload = json.loads(args.input.read_text())
    pg_dsn = pg_dsn_from_env()
    if not pg_dsn:
        print(
            "WARNING: DBT_PASSWORD_PRD unset — cannot refresh row_stats.",
            file=sys.stderr,
        )
        return 1

    if not args.baseline_manifest.exists():
        print(f"ERROR: baseline manifest missing: {args.baseline_manifest}", file=sys.stderr)
        return 1
    if not args.current_manifest.exists():
        print(f"ERROR: current manifest missing: {args.current_manifest}", file=sys.stderr)
        return 1

    cfg = load_config()
    baseline = load_manifest(args.baseline_manifest)
    current = load_manifest(args.current_manifest)

    dag_models = set(payload.get("dag_models") or [])
    impact_models = set(payload.get("impact_models") or [])
    modified = set(payload.get("modified") or [])
    prod_prefix = cfg.get("prod_schema_prefix", "dbt_prod")
    ci_prefix = payload.get("ci_schema_prefix") or cfg.get(
        "ci_schema_prefix_template", "dbt_ci_{pr_number}"
    ).format(pr_number=args.pr)

    row_stats, stats_error = build_row_stats(
        baseline=baseline,
        current=current,
        dag_models=dag_models,
        impact_models=impact_models,
        modified=modified,
        prod_prefix=prod_prefix,
        ci_prefix=ci_prefix,
        pg_dsn=pg_dsn,
    )

    payload["row_stats"] = row_stats
    payload["stats_error"] = stats_error
    payload["model_edges"] = model_edges_in_dag(current, dag_models)
    payload["row_stats_refreshed_at"] = datetime.now(timezone.utc).isoformat()

    out_path = args.input if args.in_place else args.output
    if not out_path:
        print(json.dumps(payload, indent=2))
        return 0

    out_path.write_text(json.dumps(payload, indent=2))
    downstream = [r for r in row_stats if r.get("role") == "downstream"]
    print(
        f"Wrote {out_path} — {len(row_stats)} table(s), "
        f"{len(downstream)} downstream, stats_error={stats_error!r}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
