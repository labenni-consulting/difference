"""Views in the CI DuckDB build read through the catalog names the build gave them."""
from __future__ import annotations

import duckdb
import pytest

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


# "vantilburg_dwh": unbuilt CI nodes carrying the prod database must not give the CI file the prod name.
@pytest.mark.parametrize("ci_db", ["ci", "vantilburg_dwh"])
def test_view_models_get_a_real_diff(tmp_path, monkeypatch, ci_db):
    ci, prod = _files(tmp_path)
    monkeypatch.setattr(enrich_datadiff, "load_config", dict)
    names = ["v_prod", "v_ci"]
    out = enrich_datadiff.build(
        {"dag_models": names, "modified": names, "models": [{"name": n} for n in names]},
        pr="1",
        baseline=_manifest("vantilburg_dwh", "dbt_prod_staging", names),
        current=_manifest(ci_db, "dbt_local_staging", names),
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
    # Unbuilt nodes carrying the prod database must not give the CI file the prod name.
    assert ci_catalog_name(tmp_path / "ci.duckdb", _manifest("vantilburg_dwh", "s", ["a"]), "vantilburg_dwh") == "ci"
    assert ci_catalog_name(tmp_path / "ci.duckdb", _manifest("VANTILBURG_DWH", "s", ["a"]), "vantilburg_dwh") == "ci"
    assert ci_catalog_name(tmp_path / "x.duckdb", _manifest("build", "s", ["a"]), "vantilburg_dwh") == "build"
    baseline = _manifest("vantilburg_dwh", "dbt_prod", ["a"])
    assert prod_catalog_name({}, baseline, "ci") == "vantilburg_dwh"
    assert prod_catalog_name({"duckdb_prod_catalog": "dwh"}, baseline, "ci") == "dwh"
    assert prod_catalog_name({}, {}, "ci") is None
    assert prod_catalog_name({}, _manifest("ci", "s", ["a"]), "ci") is None


def test_connect_caps_threads_and_memory(monkeypatch):
    from ci_impact.duckdb_attach import connect

    monkeypatch.setenv("CI_DUCKDB_THREADS", "3")
    monkeypatch.setenv("CI_IMPACT_DUCKDB_MEMORY", "1GB")
    ref = duckdb.connect(":memory:")
    ref.execute("SET memory_limit='1GB'")
    want = ref.execute("select current_setting('memory_limit')").fetchone()[0]
    conn = connect()
    assert conn.execute("select current_setting('threads')").fetchone()[0] == 3
    assert conn.execute("select current_setting('memory_limit')").fetchone()[0] == want
    conn.close()
    ref.close()
    monkeypatch.delenv("CI_DUCKDB_THREADS")
    conn = connect()
    assert conn.execute("select current_setting('threads')").fetchone()[0] == 2
    conn.close()


def test_connect_ignores_an_invalid_threads_value(monkeypatch):
    from ci_impact.duckdb_attach import connect

    monkeypatch.setenv("CI_DUCKDB_THREADS", "auto")
    conn = connect()
    assert conn.execute("select current_setting('threads')").fetchone()[0] == 2
    conn.close()


def test_connect_ignores_an_invalid_memory_value(monkeypatch):
    from ci_impact.duckdb_attach import connect

    monkeypatch.setenv("CI_IMPACT_DUCKDB_MEMORY", "lots")
    ref = duckdb.connect(":memory:")
    ref.execute("SET memory_limit='4GB'")
    want = ref.execute("select current_setting('memory_limit')").fetchone()[0]
    conn = connect()
    assert conn.execute("select current_setting('memory_limit')").fetchone()[0] == want
    conn.close()
    ref.close()


def test_attach_prod_without_cache_or_postgres_attaches_nothing():
    from ci_impact.duckdb_attach import attach_prod

    conn = duckdb.connect(":memory:")
    assert attach_prod(conn, pg_dsn=None, prod_duckdb_path=None, alias="vantilburg_dwh") == ([], None)
    conn.close()


def test_attach_prod_gives_the_views_name_to_the_cache(tmp_path):
    from ci_impact.duckdb_attach import attach_prod

    _, prod = _files(tmp_path)
    conn = duckdb.connect(":memory:")
    assert attach_prod(conn, pg_dsn=None, prod_duckdb_path=prod, alias="vantilburg_dwh") == (["vantilburg_dwh"], None)
    assert attach_prod(duckdb.connect(":memory:"), pg_dsn=None, prod_duckdb_path=prod, alias=None)[0] == ["prod_cache"]
    conn.close()


@pytest.mark.parametrize("ci_db", ["ci", "vantilburg_dwh"])
def test_testdiff_reads_a_view_through_the_prod_name(tmp_path, ci_db):
    from ci_impact import testdiff

    ci, prod = _files(tmp_path)
    sql = 'select * from "ci"."dbt_local_staging"."v_prod"'
    test = {"name": "assert_v", "original_file_path": "tests/assert_v.sql", "compiled_code": sql,
            "depends_on": {"nodes": ["model.p.v_prod"]}, "config": {"severity": "error"}}
    out = testdiff.build(
        test_uids=["test.p.assert_v"],
        tests_manifest={"nodes": {"test.p.assert_v": test}},
        current=_manifest(ci_db, "dbt_local_staging", ["v_prod"]),
        prod_baseline=_manifest("vantilburg_dwh", "dbt_prod_staging", ["v_prod"]),
        cfg={},
        dsn=None,
        duckdb_path=ci,
        prod_duckdb_path=prod,
    )
    assert out.get("enabled") is not False, out
    assert [t["status"] for t in out["tests"]] != ["error"], out
    assert out["tests"][0]["ci"]["error"] is None, out
