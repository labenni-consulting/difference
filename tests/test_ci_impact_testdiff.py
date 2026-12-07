"""Result diff per changed test: CI vs prod and old vs new, on attached DuckDB files."""
from __future__ import annotations

from pathlib import Path

import duckdb
import pytest

from ci_impact import testdiff

STOCK_PROD = [("A", 5), ("B", 3), ("UNKNOWN", 2)]
STOCK_CI = [("A", 5), ("B", 4)]
LEDGER = [("A", 5), ("B", 4), ("UNKNOWN", 0)]


def _db(path: Path, schema: str, tables: dict[str, list[tuple]]) -> None:
    con = duckdb.connect(str(path))
    con.execute(f"create schema {schema}")
    for name, rows in tables.items():
        con.execute(f"create table {schema}.{name} (item_no varchar, qty integer)")
        con.executemany(f"insert into {schema}.{name} values (?, ?)", rows)
    con.close()


@pytest.fixture()
def conn(tmp_path: Path):
    _db(tmp_path / "ci.duckdb", "dbt_local_marts", {"fct_stock": STOCK_CI})
    _db(tmp_path / "prod.duckdb", "dbt_prod_marts", {"fct_stock": STOCK_PROD})
    con = duckdb.connect(":memory:")
    con.execute(f"attach '{tmp_path / 'ci.duckdb'}' as ci_db (read_only)")
    con.execute(f"attach '{tmp_path / 'prod.duckdb'}' as prod_cache (read_only)")
    # The ledger is a source: it lives on prod only.
    _db(tmp_path / "src.duckdb", "xprt", {"ledger": LEDGER})
    con.execute(f"attach '{tmp_path / 'src.duckdb'}' as prod_src (read_only)")
    yield con
    con.close()


def _run(con):
    def run(sql: str):
        cur = con.execute(sql)
        cols = [d[0] for d in cur.description or ()]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    return run


def _exists(con):
    def exists(cat: str, schema: str, table: str) -> bool:
        return con.execute(
            "select 1 from information_schema.tables where table_catalog = ? and table_schema = ? and table_name = ?",
            [cat, schema, table]).fetchone() is not None
    return exists


def _manifests(new_sql: str, old_sql: str | None = None):
    model = {"name": "fct_stock", "relation_name": '"ci"."dbt_local_marts"."fct_stock"'}
    source = {"name": "ledger", "relation_name": '"vantilburg_dwh"."xprt"."ledger"'}
    test = {"name": "assert_stock", "original_file_path": "tests/assert_stock.sql", "compiled_code": new_sql,
            "depends_on": {"nodes": ["model.p.fct_stock", "source.p.xprt.ledger"]}, "config": {"severity": "error"}}
    tests_nodes = {"test.p.assert_stock": test}
    if old_sql is not None:
        tests_nodes["test.p.ci_old__assert_stock"] = {"name": "ci_old__assert_stock", "compiled_code": old_sql}
    current = {"nodes": {"model.p.fct_stock": model, "test.p.assert_stock": {"name": "assert_stock"}},
               "sources": {"source.p.xprt.ledger": source}}
    prod = {"nodes": {"model.p.fct_stock": {"name": "fct_stock", "relation_name": '"vantilburg_dwh"."dbt_prod_marts"."fct_stock"'}},
            "sources": {"source.p.xprt.ledger": source}}
    return {"nodes": tests_nodes}, current, prod


PER_KEY = '''select s.item_no, s.qty as qty_snapshot, l.qty as qty_ile
from "ci"."dbt_local_marts"."fct_stock" s
full outer join "vantilburg_dwh"."xprt"."ledger" l on s.item_no = l.item_no
where coalesce(s.qty, 0) != coalesce(l.qty, 0);'''
TOTAL = '''select sum_s, sum_l from (select (select sum(qty) from "vantilburg_dwh"."dbt_prod_marts"."fct_stock") as sum_s,
(select sum(qty) from "vantilburg_dwh"."xprt"."ledger") as sum_l) t where sum_s != sum_l'''


def _build(con, tests_manifest, current, prod, **kw):
    return testdiff.build_test_diffs(
        _run(con), test_uids=["test.p.assert_stock"], tests_manifest=tests_manifest, current=current,
        prod_baseline=prod, exists=_exists(con), ci_catalog="ci_db", prod_catalogs=["prod_cache", "prod_src"], **kw)


def test_rewrite_places_models_and_sources(conn):
    tm, cur, prod = _manifests(PER_KEY)
    index = testdiff.relation_index(tm, cur, prod)
    placer = testdiff.Placer(exists=_exists(conn), current=cur, prod_baseline=prod, ci_catalog="ci_db",
                             prod_catalogs=["prod_cache", "prod_src"])
    ci_sql, bad, used = testdiff.rewrite(PER_KEY, index, placer.ci)
    prod_sql, _, _ = testdiff.rewrite(PER_KEY, index, placer.prod)
    assert not bad
    assert '"ci_db"."dbt_local_marts"."fct_stock"' in ci_sql
    assert '"prod_cache"."dbt_prod_marts"."fct_stock"' in prod_sql
    assert '"prod_src"."xprt"."ledger"' in ci_sql and '"prod_src"."xprt"."ledger"' in prod_sql
    assert "ci_db:model.p.fct_stock" in used


def test_ci_vs_prod_and_old_vs_new(conn):
    tm, cur, prod = _manifests(PER_KEY, TOTAL)
    t = _build(conn, tm, cur, prod)["tests"][0]
    assert t["status"] == "compared" and t["kind"] == "singular" and t["severity"] == "error"
    assert t["reads_rebuilt"] == ["fct_stock"]
    # prod: A ok, B 3≠4, UNKNOWN 2≠0 → 2 failing rows; CI: B fixed, UNKNOWN gone with ledger 0 → 0
    assert t["prod"]["failures"] == 2 and t["ci"]["failures"] == 0
    cvp = t["ci_vs_prod"]
    assert cvp["same_columns"] and not cvp["identical"]
    assert (cvp["only_a"], cvp["only_b"], cvp["both"]) == (2, 0, 0)
    assert {r["kind"] for r in cvp["rows"]} == {"removed"}
    # old grand total on prod: 10 vs 9 → one row, other columns → no row diff
    assert t["old"]["failures"] == 1
    assert t["old_vs_new"]["same_columns"] is False
    assert t["old_vs_new"]["columns_a"] == ["sum_s", "sum_l"]


def test_no_rebuilt_table_reuses_prod_side(conn):
    sql = PER_KEY.replace('"ci"."dbt_local_marts"', '"vantilburg_dwh"."dbt_prod_marts"')
    tm, cur, prod = _manifests(sql)
    cur["nodes"]["model.p.fct_stock"]["relation_name"] = '"ci"."dbt_local_marts"."missing"'
    t = _build(conn, tm, cur, prod)["tests"][0]
    assert t["reads_rebuilt"] == []
    assert t["ci"] is t["prod"]
    assert t["ci_vs_prod"]["identical"] and t["ci_vs_prod"]["note"] == "reads no table this PR rebuilt"
    assert t["old"] is None and "new test" in t["old_note"]


def test_unmapped_relation_is_an_error(conn):
    tm, cur, prod = _manifests('select * from "x"."nowhere"."tbl"')
    t = _build(conn, tm, cur, prod)["tests"][0]
    assert t["status"] == "error" and '"x"."nowhere"."tbl"' in t["reason"]


def test_failing_sql_is_an_error_on_its_side(conn):
    tm, cur, prod = _manifests('select no_such_col from "ci"."dbt_local_marts"."fct_stock"')
    t = _build(conn, tm, cur, prod)["tests"][0]
    assert t["status"] == "error" and t["prod"]["error"]


def test_missing_compiled_sql_and_unit_tests_are_skipped(conn):
    tm, cur, prod = _manifests(PER_KEY)
    tm["nodes"]["test.p.assert_stock"].pop("compiled_code")
    t = _build(conn, tm, cur, prod)["tests"][0]
    assert t["status"] == "skipped" and "compiled" in t["reason"]
    cur["unit_tests"] = {"unit_test.p.fct_stock.u1": {"name": "u1"}}
    out = testdiff.build_test_diffs(_run(conn), test_uids=["unit_test.p.fct_stock.u1"], tests_manifest={"nodes": {}},
                                    current=cur, prod_baseline=prod, exists=_exists(conn), ci_catalog="ci_db",
                                    prod_catalogs=["prod_cache"])
    assert out["tests"][0]["status"] == "skipped" and out["tests"][0]["kind"] == "unit"


def test_max_tests_cap(conn):
    tm, cur, prod = _manifests(PER_KEY)
    out = testdiff.build_test_diffs(_run(conn), test_uids=["test.p.assert_stock", "test.p.zz"], tests_manifest=tm,
                                    current=cur, prod_baseline=prod, exists=_exists(conn), ci_catalog="ci_db",
                                    prod_catalogs=["prod_cache", "prod_src"], max_tests=1)
    assert out["tests"][1]["status"] == "skipped" and "first 1" in out["tests"][1]["reason"]


def test_build_without_changed_tests_is_disabled():
    out = testdiff.build(test_uids=[], tests_manifest={}, current={}, prod_baseline={}, cfg={}, dsn=None,
                         duckdb_path=None, prod_duckdb_path=None)
    assert out == {"enabled": False, "reason": "no changed tests", "tests": []}
