#!/usr/bin/env python3
"""Add the row-level ``datadiff`` block to ci_impact.json (needs PG access; VPN locally)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())

from .datadiff import build_datadiff_payload, volatile_columns
from .keys import key_resolver
from .manifest import _node_by_name, node_meta
from .warehouse import fetch_rows
from .payload import load_config, load_manifest, pg_schema_table, relation_exists


def _dsn() -> str | None:
    dsn = os.environ.get("PR_IMPACT_PG_DSN")
    if dsn or not os.environ.get("DBT_PASSWORD_PRD"):
        return dsn
    host = os.environ.get("DBT_PG_HOST")
    dbname = os.environ.get("DBT_PG_DBNAME")
    if not host or not dbname:
        return None
    user = os.environ.get("DBT_PG_USER", "dbt")
    return (
        f"host={host} port=5432 dbname={dbname} sslmode=require "
        "keepalives=1 keepalives_idle=20 keepalives_interval=10 keepalives_count=6 "
        f"user={user} password={os.environ['DBT_PASSWORD_PRD']}"
    )


def build(payload: dict, *, pr: str, baseline: dict, current: dict, dsn: str | None) -> dict:
    if not dsn:
        return {"enabled": False, "reason": "no pg dsn", "models": [], "skipped": []}
    cfg = load_config()
    prod_prefix = cfg.get("prod_schema_prefix", "dbt_prod")
    ci_prefix = cfg.get("ci_schema_prefix_template", "dbt_ci_{pr_number}").format(pr_number=pr)
    try:
        import psycopg2

        conn = psycopg2.connect(dsn)
        conn.autocommit = True
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": str(exc), "models": [], "skipped": []}
    try:
        def relation_for(name: str):
            ci = pg_schema_table(current, name, ci_prefix)
            if ci is None or not relation_exists(conn, *ci):
                raise RuntimeError("no built table found for this model (slim-CI did not build it, or run it in your personal schema first) — cannot diff")
            prod = pg_schema_table(baseline, name, prod_prefix)
            if prod is not None and not relation_exists(conn, *prod):
                prod = None
            return prod, ci

        resolve_key = key_resolver(current, cfg)
        global_ignore = {str(c): "configured (datadiff_exclude_columns)" for c in cfg.get("datadiff_exclude_columns") or []}

        def exclude_for(name: str) -> dict[str, str]:
            node = _node_by_name(current, name) or {}
            out = dict(global_ignore)
            for c in volatile_columns(node.get("raw_code") or node.get("compiled_code")):
                out[c] = "build time — changes on every run"
            meta = node_meta(current, name).get("pr_impact_ignore_columns") or []
            for c in [meta] if isinstance(meta, str) else meta:
                out[str(c)] = "ignored (meta.pr_impact_ignore_columns)"
            return out

        rd = cfg.get("datadiff_round_decimals", cfg.get("parity_round_decimals"))
        return build_datadiff_payload(
            lambda sql: fetch_rows(conn, sql),
            models=set(payload.get("dag_models") or []),
            edges=payload.get("model_edges") or [],
            modified=set(payload.get("modified") or []),
            relation_for=relation_for,
            key_for=lambda name: resolve_key(name)[0],
            key_source_for=lambda name: resolve_key(name)[1],
            exclude_for=exclude_for,
            round_decimals=int(rd) if rd is not None else None,
            dialect="postgres",
            row_limit=int(cfg.get("datadiff_row_limit", 100)),
            max_rows=int(cfg.get("datadiff_max_rows", 5_000_000)),
            sample_mod=int(cfg.get("datadiff_sample_mod", 20)),
            column_edges={m["name"]: m.get("column_edges") or [] for m in payload.get("models") or []},
            model_code={
                m["name"]: {
                    "path": m.get("path"),
                    "sql_diff": m.get("sql_diff"),
                    "sql": (_node_by_name(current, m["name"]) or {}).get("raw_code"),
                }
                for m in payload.get("models") or []
            },
        )
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--baseline-manifest", type=Path, default=ROOT / "target/prev_state/manifest.json")
    parser.add_argument("--current-manifest", type=Path, default=ROOT / "target/manifest.json")
    parser.add_argument("--in-place", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()

    payload = json.loads(args.input.read_text())
    if not args.baseline_manifest.exists() or not args.current_manifest.exists():
        print("WARNING: manifest paths missing — no datadiff block added.", file=sys.stderr)
        return 0
    payload["datadiff"] = build(
        payload,
        pr=args.pr,
        baseline=load_manifest(args.baseline_manifest),
        current=load_manifest(args.current_manifest),
        dsn=_dsn(),
    )
    out = args.input if args.in_place else args.output
    text = json.dumps(payload, indent=2, default=str)
    if out:
        out.write_text(text)
        print(f"Wrote {out}")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
