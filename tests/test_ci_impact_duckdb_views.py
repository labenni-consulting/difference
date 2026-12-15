"""Views in the CI DuckDB build read through the catalog names the build gave them."""
from __future__ import annotations

import duckdb

from ci_impact import enrich_datadiff
from ci_impact.duckdb_attach import ci_catalog_name, prod_catalog_name


def _node(name: str, db: str, schema: str) -> dict:
    return {
        "name": name,
        "resource_type": "model",
        "database": db,
        "schema": schema,
        "relation_name": f'"{db}"."{schema}"."{name}"',
        "raw_code": "select 1",
    }


def _manifest(db: str, schema: str, names: list[str]) -> dict:
    return {"metadata": {"adapter_type": "duckdb"}, "nodes": {f"model.p.{n}": _node(n, db, schema) for n in names}}


def _files(tmp_path):
    """A prod cache plus a CI build that, like dbt-duckdb, ATTACHes it as vantilburg_dwh."""
    prod, ci = tmp_path / "prod_cache.duckdb", tmp_path / "ci.duckdb"
    p = duckdb.connect(str(prod))
    p.execute("create schema dbt_prod_raw; create table dbt_prod_raw.src as select * from (values (1, 'a'), (2, 'b')) t(id, v)")
    p.execute("create schema dbt_prod_staging")
    p.execute("create table dbt_prod_staging.v_prod as select * from (values (1, 'a'), (2, 'b')) t(id, v)")
    p.execute("create table dbt_prod_staging.v_ci as select * from (values (1, 'a'), (2, 'b')) t(id, v)")
    p.close()
    c = duckdb.connect(str(ci))
    c.execute(f"attach '{prod}' as vantilburg_dwh (read_only)")
    c.execute("create schema dbt_local_staging")
    c.execute("create table dbt_local_staging.t as select * from (values (1, 'a'), (2, 'B')) t(id, v)")
    c.execute('create view dbt_local_staging.v_prod as select * from "vantilburg_dwh"."dbt_prod_raw"."src"')
    c.execute('create view dbt_local_staging.v_ci as select * from "ci"."dbt_local_staging"."t"')
    c.close()
    return ci, prod


def test_view_models_get_a_real_diff(tmp_path, monkeypatch):
    ci, prod = _files(tmp_path)
    monkeypatch.setattr(enrich_datadiff, "load_config", dict)
    names = ["v_prod", "v_ci"]
    out = enrich_datadiff.build(
        {"dag_models": names, "modified": names, "models": [{"name": n} for n in names]},
        pr="1",
        baseline=_manifest("vantilburg_dwh", "dbt_prod_staging", names),
        current=_manifest("ci", "dbt_local_staging", names),
        dsn=None,
        duckdb_path=ci,
        prod_duckdb_path=prod,
    )
    assert out.get("enabled") is not False, out
    models = {m["model"]: m for m in out["models"]}
    assert out["summary"]["errors"] == 0, out
    assert {m["rows_prod"] for m in models.values()} == {2}
    assert models["v_prod"]["status"] == "identical"
    assert models["v_ci"]["status"] == "changed"


def test_catalog_names(tmp_path):
    assert ci_catalog_name(tmp_path / "ci.duckdb") == "ci"
    assert ci_catalog_name(tmp_path / "memory.duckdb") == "ci_db"
    assert ci_catalog_name(tmp_path / "x.duckdb", _manifest("build", "s", ["a"])) == "build"
    baseline = _manifest("vantilburg_dwh", "dbt_prod", ["a"])
    assert prod_catalog_name({}, baseline, "ci") == "vantilburg_dwh"
    assert prod_catalog_name({"duckdb_prod_catalog": "dwh"}, baseline, "ci") == "dwh"
    assert prod_catalog_name({}, {}, "ci") is None
    assert prod_catalog_name({}, _manifest("ci", "s", ["a"]), "ci") is None


def test_connect_caps_threads_and_memory(monkeypatch):
    from ci_impact.duckdb_attach import connect

    monkeypatch.setenv("CI_DUCKDB_THREADS", "3")
    monkeypatch.setenv("CI_IMPACT_DUCKDB_MEMORY", "1GB")
    conn = connect()
    assert conn.execute("select current_setting('threads')").fetchone()[0] == 3
    assert "953" in str(conn.execute("select current_setting('memory_limit')").fetchone()[0])  # 1GB = 953.6 MiB
    monkeypatch.delenv("CI_DUCKDB_THREADS")
    assert connect().execute("select current_setting('threads')").fetchone()[0] == 2
