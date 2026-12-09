#!/usr/bin/env python3
"""Add the row-level ``datadiff`` block to ci_impact.json (needs PG access; VPN locally)."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())

from .datadiff import build_datadiff_payload, lit, volatile_columns
from .testdiff import scrub_dsn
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


def _duckdb_fetch_rows(conn: object, sql: str) -> list[dict]:
    cur = conn.execute(sql)  # type: ignore[attr-defined]
    cols = [d[0] for d in (cur.description or ())]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _duckdb_relation_exists(conn: object, catalog: str, schema: str, table: str) -> bool:
    row = conn.execute(  # type: ignore[attr-defined]
        "select 1 from information_schema.tables "
        "where table_catalog = ? and table_schema = ? and table_name = ? limit 1",
        [catalog, schema, table],
    ).fetchone()
    return row is not None


def _run_datadiff(
    run: object,
    *,
    payload: dict,
    cfg: dict,
    current: dict,
    relation_for: object,
    dialect: str,
) -> dict:
    resolve_key = key_resolver(current, cfg)
    global_ignore = {
        str(c): "configured (datadiff_exclude_columns)"
        for c in cfg.get("datadiff_exclude_columns") or []
    }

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
        run,  # type: ignore[arg-type]
        models=set(payload.get("dag_models") or []),
        edges=payload.get("model_edges") or [],
        modified=set(payload.get("modified") or []),
        relation_for=relation_for,  # type: ignore[arg-type]
        key_for=lambda name: resolve_key(name)[0],
        key_source_for=lambda name: resolve_key(name)[1],
        exclude_for=exclude_for,
        round_decimals=int(rd) if rd is not None else None,
        dialect=dialect,
        row_limit=int(cfg.get("datadiff_row_limit", 100)),
        max_rows=int(cfg.get("datadiff_max_rows", 5_000_000)),
        sample_mod=int(cfg.get("datadiff_sample_mod", 20)),
        ci_partial=bool(cfg.get("datadiff_ci_partial", False)),
        column_edges={m["name"]: m.get("column_edges") or [] for m in payload.get("models") or []},
        model_code={
            m["name"]: {
                "path": m.get("path"),
                "sql_diff": m.get("sql_diff"),
                "sql": (_node_by_name(current, m["name"]) or {}).get("raw_code"),
                "compiled_sql": (_node_by_name(current, m["name"]) or {}).get("compiled_code"),
                "alias": (_node_by_name(current, m["name"]) or {}).get("alias"),
                "identifier": ((_node_by_name(current, m["name"]) or {}).get("relation_name") or "")
                .replace('"', "").split(".")[-1] or None,
            }
            for m in payload.get("models") or []
        },
    )


def _build_duckdb(
    payload: dict,
    *,
    cfg: dict,
    baseline: dict,
    current: dict,
    dsn: str | None,
    duckdb_path: Path,
    prod_duckdb_path: Path | None,
) -> dict:
    try:
        import duckdb

        conn = duckdb.connect(":memory:")
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": str(exc), "models": [], "skipped": []}
    prod_prefix = cfg.get("prod_schema_prefix", "dbt_prod")
    ci_prefix = cfg.get("duckdb_schema_prefix", "dbt_local")
    try:
        conn.execute(f"ATTACH {lit(str(duckdb_path))} AS ci_db (READ_ONLY)")
        prod_catalogs: list[str] = []
        pg_err: str | None = None
        if dsn:
            try:
                conn.execute("INSTALL postgres; LOAD postgres;")
                conn.execute(f"ATTACH {lit(dsn)} AS prod_pg (TYPE POSTGRES, READ_ONLY)")
                prod_catalogs.append("prod_pg")
            except Exception as exc:  # noqa: BLE001
                pg_err = scrub_dsn(str(exc), dsn)
        if prod_duckdb_path and prod_duckdb_path.exists():
            conn.execute(f"ATTACH {lit(str(prod_duckdb_path))} AS prod_cache (READ_ONLY)")
            prod_catalogs.append("prod_cache")
        if not prod_catalogs:
            reason = pg_err or "no prod source (no pg dsn or prod duckdb cache)"
            return {"enabled": False, "reason": reason, "models": [], "skipped": []}

        def relation_for(name: str):
            ci = pg_schema_table(current, name, ci_prefix)
            if ci is None or not _duckdb_relation_exists(conn, "ci_db", *ci):
                raise RuntimeError(
                    "no built table found for this model (slim-CI did not build it, or run it in your personal schema first) — cannot diff"
                )
            ci_rel = ("ci_db", ci[0], ci[1])
            prod_base = pg_schema_table(baseline, name, prod_prefix)
            prod_rel = None
            if prod_base is not None:
                for cat in prod_catalogs:
                    if _duckdb_relation_exists(conn, cat, *prod_base):
                        prod_rel = (cat, prod_base[0], prod_base[1])
                        break
            return prod_rel, ci_rel

        return _run_datadiff(
            lambda sql: _duckdb_fetch_rows(conn, sql),
            payload=payload,
            cfg=cfg,
            current=current,
            relation_for=relation_for,
            dialect="duckdb",
        )
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": scrub_dsn(str(exc), dsn), "models": [], "skipped": []}
    finally:
        conn.close()


def build(
    payload: dict,
    *,
    pr: str,
    baseline: dict,
    current: dict,
    dsn: str | None,
    duckdb_path: str | Path | None = None,
    prod_duckdb_path: str | Path | None = None,
) -> dict:
    cfg = load_config()
    adapter_type = (current.get("metadata") or {}).get("adapter_type")
    resolved_duckdb = Path(duckdb_path) if duckdb_path else (
        Path(p) if (p := os.environ.get("DBT_DUCKDB_PATH")) else None
    )
    resolved_prod_duckdb = Path(prod_duckdb_path) if prod_duckdb_path else (
        Path(p) if (p := os.environ.get("DBT_DUCKDB_PROD_CACHE_PATH")) else None
    )
    if resolved_duckdb and resolved_duckdb.exists() and (adapter_type == "duckdb" or not dsn):
        return _build_duckdb(
            payload,
            cfg=cfg,
            baseline=baseline,
            current=current,
            dsn=dsn,
            duckdb_path=resolved_duckdb,
            prod_duckdb_path=resolved_prod_duckdb,
        )
    if not dsn:
        return {"enabled": False, "reason": "no pg dsn", "models": [], "skipped": []}
    prod_prefix = cfg.get("prod_schema_prefix", "dbt_prod")
    ci_prefix = cfg.get("ci_schema_prefix_template", "dbt_ci_{pr_number}").format(pr_number=pr)
    try:
        import psycopg2

        conn = psycopg2.connect(dsn)
        conn.autocommit = True
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": scrub_dsn(str(exc), dsn), "models": [], "skipped": []}
    try:
        def relation_for(name: str):
            ci = pg_schema_table(current, name, ci_prefix)
            if ci is None or not relation_exists(conn, *ci):
                raise RuntimeError("no built table found for this model (slim-CI did not build it, or run it in your personal schema first) — cannot diff")
            prod = pg_schema_table(baseline, name, prod_prefix)
            if prod is not None and not relation_exists(conn, *prod):
                prod = None
            return prod, ci

        return _run_datadiff(
            lambda sql: fetch_rows(conn, sql),
            payload=payload,
            cfg=cfg,
            current=current,
            relation_for=relation_for,
            dialect="postgres",
        )
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True)
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--baseline-manifest", type=Path, default=ROOT / "target/prev_state/manifest.json")
    parser.add_argument("--current-manifest", type=Path, default=ROOT / "target/manifest.json")
    parser.add_argument("--duckdb-path", type=Path, default=None)
    parser.add_argument("--prod-duckdb-path", type=Path, default=None)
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
        duckdb_path=args.duckdb_path,
        prod_duckdb_path=args.prod_duckdb_path,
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
