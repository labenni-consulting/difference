"""Attach the CI DuckDB build and its prod source under the catalog names its views use.

A DuckDB view stores its query with fully qualified relation names. dbt-duckdb names
the build's own catalog after the file stem (``/ci-handoff/ci.duckdb`` -> ``ci``) and
deferred parents keep the prod database name (``vantilburg_dwh``). The prod name is the
one that matters: a view on a deferred parent read through another alias fails with
``Catalog "..." does not exist``. A reference to the file's own catalog resolves under
any alias (measured with duckdb 2.0.1), so the CI name is a precaution: the CI file is
still attached under the name the build used, which the trial run in vt-dbt was proven with.
"""
from __future__ import annotations

import os
from collections import Counter
from pathlib import Path
from typing import Any

from .datadiff import lit

# DuckDB's own catalogs: attaching a file under one of these names fails.
_RESERVED = {"memory", "system", "temp", "main"}


def connect() -> Any:
    """In-memory DuckDB with a thread and memory cap.

    Left alone, DuckDB sizes its thread pool from the host's cores; inside a container
    capped by a CPU quota (``docker run --cpus``) that can livelock instead of slowing
    down. ``CI_DUCKDB_THREADS`` (default 2) and ``CI_IMPACT_DUCKDB_MEMORY`` (default 4GB)
    set the caps. Above the memory cap DuckDB spills to ``.tmp`` in the working
    directory (``/work/.tmp`` in vt-dbt's CI container), so that directory must be
    writable.
    """
    import duckdb

    conn = duckdb.connect(":memory:")
    try:
        threads = int(os.environ.get("CI_DUCKDB_THREADS") or 2)
    except ValueError:
        threads = 2
    conn.execute(f"SET threads = {max(threads, 1)}")
    try:
        conn.execute(f"SET memory_limit = {lit(os.environ.get('CI_IMPACT_DUCKDB_MEMORY') or '4GB')}")
    except duckdb.Error:
        conn.execute("SET memory_limit = '4GB'")
    return conn


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _usable(name: Any) -> bool:
    return bool(name) and str(name).lower() not in _RESERVED


def _main_database(manifest: dict[str, Any]) -> str | None:
    dbs = Counter(
        n.get("database")
        for n in (manifest.get("nodes") or {}).values()
        if n.get("resource_type") in {"model", "seed", "snapshot"} and n.get("database")
    )
    return dbs.most_common(1)[0][0] if dbs else None


def ci_catalog_name(duckdb_path: Path, current: dict[str, Any] | None = None, prod: str | None = None) -> str:
    """The catalog the build wrote its refs with (a precaution, see the module docstring).

    The current manifest's database for a duckdb build, else the file stem (which
    dbt-duckdb uses as the database name), else ``ci_db``. A manifest database equal
    to the prod database (``prod``) is skipped: then the unbuilt nodes carry the prod
    name, and taking it would leave no name for the prod catalog.
    """
    if current and (current.get("metadata") or {}).get("adapter_type") == "duckdb":
        db = _main_database(current)
        if _usable(db) and not (prod and str(db).lower() == str(prod).lower()):
            return str(db)
    stem = Path(duckdb_path).stem
    return stem if _usable(stem) else "ci_db"


def prod_database(cfg: dict[str, Any], baseline: dict[str, Any]) -> str | None:
    """The prod database name: ``duckdb_prod_catalog`` or the prod manifest's database."""
    return cfg.get("duckdb_prod_catalog") or _main_database(baseline)


def prod_catalog_name(cfg: dict[str, Any], baseline: dict[str, Any], ci_catalog: str) -> str | None:
    """The catalog deferred relations point at: :func:`prod_database`, unless it clashes with the CI name."""
    name = prod_database(cfg, baseline)
    if not _usable(name) or str(name).lower() == ci_catalog.lower():
        return None
    return str(name)


def attach_ci(conn: Any, duckdb_path: Path, current: dict[str, Any] | None = None, prod: str | None = None) -> str:
    """Attach the CI build read-only under :func:`ci_catalog_name`; returns that name."""
    name = ci_catalog_name(duckdb_path, current, prod)
    conn.execute(f"ATTACH {lit(str(duckdb_path))} AS {_q(name)} (READ_ONLY)")
    return name


def attach_prod(
    conn: Any,
    *,
    pg_dsn: str | None,
    prod_duckdb_path: Path | None,
    alias: str | None,
) -> tuple[list[str], str | None]:
    """Attach the prod cache and/or Postgres; returns (catalogs in lookup order, pg error).

    The views' prod name (``alias``) goes to the cache when there is one, because the CI
    build read its deferred parents from that file; otherwise to Postgres.

    Known limitation: when the CI build fell back to live Postgres for a parent missing
    from the cache, a view on that parent fails here, because the prod name points at the
    cache.
    """
    has_cache = bool(prod_duckdb_path and Path(prod_duckdb_path).exists())
    pg_name = alias if alias and not has_cache else "prod_pg"
    cache_name = alias if alias and has_cache else "prod_cache"
    catalogs: list[str] = []
    pg_err: str | None = None
    if pg_dsn:
        try:
            conn.execute("INSTALL postgres; LOAD postgres;")
            conn.execute(f"ATTACH {lit(pg_dsn)} AS {_q(pg_name)} (TYPE POSTGRES, READ_ONLY)")
            catalogs.append(pg_name)
        except Exception as exc:  # noqa: BLE001
            pg_err = str(exc)
    if has_cache:
        conn.execute(f"ATTACH {lit(str(prod_duckdb_path))} AS {_q(cache_name)} (READ_ONLY)")
        catalogs.append(cache_name)
    return catalogs, pg_err
