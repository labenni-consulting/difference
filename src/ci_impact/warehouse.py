"""Live PostgreSQL row-count statistics for the impact closure."""
from __future__ import annotations

from pathlib import Path  # noqa: F401
from typing import Any

from .manifest import model_nodes


def pg_schema_table(
    manifest: dict[str, Any], model_name: str, schema_prefix: str
) -> tuple[str, str] | None:
    for _uid, node in model_nodes(manifest).items():
        if node.get("name") != model_name:
            continue
        rel = node.get("relation_name")
        if rel:
            parts = [p for p in str(rel).replace('"', "").split(".") if p]
            if len(parts) >= 2:
                return parts[-2], parts[-1]
        custom = (node.get("config") or {}).get("schema") or node.get("schema")
        if custom:
            if str(custom).startswith(schema_prefix):
                return str(custom), model_name
            return f"{schema_prefix}_{custom}", model_name
        return schema_prefix, model_name
    return None


def fetch_rows(conn: Any, sql: str) -> list[dict[str, Any]]:
    """Run a read-only SQL query and return rows as dictionaries."""
    import psycopg2.extras

    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute(sql)
        return [dict(row) for row in cur.fetchall()]


def relation_exists(conn: Any, schema: str, table: str) -> bool:
    with conn.cursor() as cur:
        cur.execute(
            """
            select 1
            from information_schema.tables
            where table_schema = %s and table_name = %s
            limit 1
            """,
            (schema, table),
        )
        return cur.fetchone() is not None


def row_count(conn: Any, schema: str, table: str) -> int | None:
    if not relation_exists(conn, schema, table):
        return None
    with conn.cursor() as cur:
        cur.execute(f'select count(*)::bigint from "{schema}"."{table}"')
        row = cur.fetchone()
    return int(row[0]) if row else None


def build_row_stats(
    *,
    baseline: dict[str, Any],
    current: dict[str, Any],
    dag_models: set[str],
    impact_models: set[str],
    modified: set[str],
    prod_prefix: str,
    ci_prefix: str,
    pg_dsn: str,
) -> tuple[list[dict[str, Any]], str | None]:
    """Prod vs CI row counts for every model in the impact DAG subgraph."""
    row_stats: list[dict[str, Any]] = []
    stats_error: str | None = None
    try:
        import psycopg2

        conn = psycopg2.connect(pg_dsn)
        conn.autocommit = True
        for name in sorted(dag_models):
            in_impact = name in impact_models
            is_modified = name in modified
            prod_rel = pg_schema_table(baseline, name, prod_prefix)
            ci_rel = pg_schema_table(current, name, ci_prefix)
            prod_n = row_count(conn, prod_rel[0], prod_rel[1]) if prod_rel else None
            ci_n = row_count(conn, ci_rel[0], ci_rel[1]) if ci_rel else None
            delta: int | None = None
            prod_note: str | None = None
            if prod_n is None and prod_rel is None:
                prod_note = "no prod relation (new model)"
            elif prod_n is None and prod_rel and not relation_exists(
                conn, prod_rel[0], prod_rel[1]
            ):
                prod_note = "prod table missing (defer baseline)"
            if prod_n is not None and ci_n is not None:
                delta = ci_n - prod_n
            if is_modified:
                role = "modified"
            elif in_impact:
                role = "downstream"
            else:
                role = "upstream"
            row_stats.append(
                {
                    "model": name,
                    "role": role,
                    "prod_rows": prod_n,
                    "ci_rows": ci_n,
                    "delta": delta,
                    "prod_note": prod_note,
                    "ci_schema": ci_rel[0] if ci_rel else None,
                    "prod_schema": prod_rel[0] if prod_rel else None,
                }
            )
        conn.close()
    except Exception as exc:  # noqa: BLE001
        stats_error = str(exc)
    return row_stats, stats_error
