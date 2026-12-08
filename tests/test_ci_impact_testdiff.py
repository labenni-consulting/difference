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


def test_prod_side_never_reads_a_ci_schema_for_a_model_prod_lacks():
    # The CI schema also exists on prod Postgres; a model the PR adds must not be placed there as "prod".
    new = {"nodes": {"model.p.fct_new": {"relation_name": '"ci"."dbt_ci_9_marts"."fct_new"'},
                     "model.p.fct_old": {"relation_name": '"ci"."dbt_ci_9_marts"."fct_old"'}},
           "sources": {"source.p.x.src": {"relation_name": '"d"."xprt"."src"'}}}
    prod = {"nodes": {"model.p.fct_old": {"relation_name": '"d"."dbt_prod_marts"."fct_old"'}},
            "sources": new["sources"]}
    placer = testdiff.Placer(exists=lambda cat, schema, table: True, current=new, prod_baseline=prod,
                             ci_catalog=None, prod_catalogs=["prod_pg"])
    assert placer.prod("model.p.fct_new", ("dbt_ci_9_marts", "fct_new")) is None
    assert placer.prod("model.p.fct_old", ("dbt_ci_9_marts", "fct_old")) == ("prod_pg", "dbt_prod_marts", "fct_old")
    assert placer.prod("source.p.x.src", ("xprt", "src")) == ("prod_pg", "xprt", "src")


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


def test_modified_model_without_ci_table_is_unavailable_not_identical(conn):
    tm, cur, prod = _manifests(PER_KEY)
    exists = _exists(conn)
    out = testdiff.build_test_diffs(
        _run(conn), test_uids=["test.p.assert_stock"], tests_manifest=tm, current=cur, prod_baseline=prod,
        exists=lambda c, s_, t_: c != "ci_db" and exists(c, s_, t_), ci_catalog="ci_db",
        prod_catalogs=["prod_cache", "prod_src"], modified_models={"model.p.fct_stock"})
    t = out["tests"][0]
    assert t["ci"]["error"] and "CI build" in t["ci"]["error"]
    assert t["ci_vs_prod"] is None and t["status"] == "error"
    assert t["prod"]["failures"] == 2  # the prod side still runs


def test_modified_model_with_no_ci_catalog_is_unavailable(conn):
    tm, cur, prod = _manifests(PER_KEY)
    out = testdiff.build_test_diffs(
        _run(conn), test_uids=["test.p.assert_stock"], tests_manifest=tm, current=cur, prod_baseline=prod,
        exists=_exists(conn), ci_catalog=None, prod_catalogs=["prod_cache", "prod_src"],
        modified_models={"model.p.fct_stock"})
    t = out["tests"][0]
    assert t["ci"]["error"] and t["ci_vs_prod"] is None


def test_unmodified_models_without_ci_catalog_stay_identical_with_note(conn):
    sql = PER_KEY.replace('"ci"."dbt_local_marts"', '"vantilburg_dwh"."dbt_prod_marts"')
    tm, cur, prod = _manifests(sql)
    out = testdiff.build_test_diffs(
        _run(conn), test_uids=["test.p.assert_stock"], tests_manifest=tm, current=cur, prod_baseline=prod,
        exists=_exists(conn), ci_catalog=None, prod_catalogs=["prod_cache", "prod_src"])
    t = out["tests"][0]
    assert t["ci_vs_prod"]["identical"] and t["ci_vs_prod"]["note"] == "reads no table this PR rebuilt"


def test_new_model_only_in_ci_runs_ci_side_and_marks_prod_unavailable(conn):
    sql = 'select * from "ci"."dbt_local_marts"."fct_new"'
    tm, cur, prod = _manifests(sql, TOTAL)
    cur["nodes"]["model.p.fct_new"] = {"name": "fct_new", "relation_name": '"ci"."dbt_local_marts"."fct_new"'}
    # fct_new exists only in the CI catalog: build it through a writable copy of the CI file
    exists = _exists(conn)
    real_run = _run(conn)

    def fake_exists(cat, schema, table):
        return (cat, table) == ("ci_db", "fct_new") or exists(cat, schema, table)

    def fake_run(q_):
        return real_run(q_.replace('"ci_db"."dbt_local_marts"."fct_new"', '"ci_db"."dbt_local_marts"."fct_stock"'))

    out = testdiff.build_test_diffs(
        fake_run, test_uids=["test.p.assert_stock"], tests_manifest=tm, current=cur, prod_baseline=prod,
        exists=fake_exists, ci_catalog="ci_db", prod_catalogs=["prod_cache", "prod_src"])
    t = out["tests"][0]
    assert t["ci"]["error"] is None and t["ci"]["failures"] == 2
    assert t["prod"]["error"] and t["ci_vs_prod"] is None and t["old_vs_new"] is None
    assert "cannot run on prod" in t["old_note"]


def test_compare_is_not_comparable_when_a_side_is_truncated(tmp_path):
    con = duckdb.connect(":memory:")
    con.execute("create table a as select range as v from range(20)")
    con.execute("create table b as select range as v from range(20)")
    run = _run(con)
    sa = testdiff.run_side(run, "a", "select * from a", row_limit=5, max_rows=10)
    sb = testdiff.run_side(run, "b", "select * from b", row_limit=5, max_rows=10)
    assert sa["truncated"]
    cmp = testdiff.compare(run, "a", "b", sa, sb, row_limit=5)
    assert cmp["identical"] is None and cmp["both"] is None and "truncated" in cmp["note"]


def test_old_vs_new_same_columns_added_and_removed():
    con = duckdb.connect(":memory:")
    con.execute("create table o as select * from (values (1), (2), (3)) t(v)")
    con.execute("create table n as select * from (values (2), (3), (4)) t(v)")
    run = _run(con)
    so = testdiff.run_side(run, "o", "select * from o", row_limit=10, max_rows=100)
    sn = testdiff.run_side(run, "n", "select * from n", row_limit=10, max_rows=100)
    cmp = testdiff.compare(run, "o", "n", so, sn, row_limit=10)
    assert cmp["same_columns"] and not cmp["identical"]
    assert (cmp["only_a"], cmp["only_b"], cmp["both"]) == (1, 1, 2)
    assert {(r["kind"], r["values"]["v"]) for r in cmp["rows"]} == {("removed", 1), ("added", 4)}
    same = testdiff.compare(run, "o", "o", so, so, row_limit=10)
    assert same["identical"] is True


def test_compare_columns_that_differ_in_case_use_side_a_names():
    con = duckdb.connect(":memory:")
    con.execute("create table o as select 1 as V")
    con.execute("create table n as select 2 as v")
    run = _run(con)
    so = testdiff.run_side(run, "o", "select * from o", row_limit=10, max_rows=100)
    sn = testdiff.run_side(run, "n", "select * from n", row_limit=10, max_rows=100)
    cmp = testdiff.compare(run, "o", "n", so, sn, row_limit=10)
    assert cmp["columns_b"] == cmp["columns_a"] == ["V"]
    assert all("V" in r["values"] for r in cmp["rows"])


def test_missing_old_copy_for_existing_test_says_not_compiled(conn):
    tm, cur, prod = _manifests(TOTAL)
    t = _build(conn, tm, cur, prod, base_test_uids={"test.p.assert_stock"})["tests"][0]
    assert "could not be compiled" in t["old_note"]
    t = _build(conn, tm, cur, prod)["tests"][0]
    assert "new test" in t["old_note"]


def test_scrub_dsn_removes_connection_string_and_password():
    dsn = "host=db port=5432 user=dbt password=s3cret dbname=x"
    msg = f'IO Error: Unable to connect to Postgres at "{dsn}": refused; also password=other'
    out = testdiff.scrub_dsn(msg, dsn)
    assert "s3cret" not in out and "other" not in out and "<dsn>" in out


def test_build_hides_the_dsn_when_attach_fails(monkeypatch, tmp_path):
    dsn = "host=nonexistent.invalid port=5432 user=dbt password=probe123 dbname=x"
    import duckdb as ddb

    class Conn:
        def execute(self, sql, *a):
            if "ATTACH" in sql and "POSTGRES" in sql:
                raise RuntimeError(f'Unable to connect to Postgres at "{dsn}"')
            return self

        def close(self):
            pass

    monkeypatch.setattr(ddb, "connect", lambda *a, **k: Conn())
    out = testdiff.build(test_uids=["t"], tests_manifest={}, current={}, prod_baseline={}, cfg={}, dsn=dsn,
                         duckdb_path=None, prod_duckdb_path=None)
    assert out["enabled"] is False and "probe123" not in out["reason"]


def test_every_tab_path_has_a_static_web_app_rewrite():
    import json
    import re

    root = Path(testdiff.__file__).parent
    js = (root / "assets" / "ci_impact_page.js").read_text()
    paths = re.findall(r"'(/ci/[a-z]+)'", js.split("const TAB_PATHS", 1)[1].split("};", 1)[0])
    routes = {r["route"] for r in json.loads((root / "ci_staticwebapp.config.json").read_text())["routes"]
              if r.get("rewrite") == "/ci/index.html"}
    assert paths and set(paths) <= routes, set(paths) - routes


SLOW = "select count(*) as n from range(1000000) a, range(1000000) b where (a.range + b.range) % 7 = -1"


def test_slow_side_times_out_and_the_connection_keeps_working(conn):
    import time

    tm, cur, prod = _manifests(SLOW)
    t0 = time.monotonic()
    out = _build(conn, tm, cur, prod, timeout_s=0.5, interrupt=conn.interrupt)["tests"][0]
    assert time.monotonic() - t0 < 30
    assert out["status"] == "error"
    assert out["prod"]["error"] == "time-out after 0.5 s"
    assert out["prod"]["failures"] is None
    # The same connection still serves temp tables and normal queries after the interrupt.
    side = testdiff.run_side(_run(conn), "after", "select 1 as x", row_limit=5, max_rows=10)
    assert side["error"] is None and side["failures"] == 1


def test_time_out_of_one_test_leaves_the_other_tests_and_sides(conn):
    tm, cur, prod = _manifests(PER_KEY)
    tm["nodes"]["test.p.slow"] = {"name": "slow", "compiled_code": SLOW, "original_file_path": "tests/slow.sql",
                                 "depends_on": {"nodes": []}}
    out = testdiff.build_test_diffs(
        _run(conn), test_uids=["test.p.assert_stock", "test.p.slow"], tests_manifest=tm, current=cur,
        prod_baseline=prod, exists=_exists(conn), ci_catalog="ci_db", prod_catalogs=["prod_cache", "prod_src"],
        timeout_s=0.5, interrupt=conn.interrupt)
    by = {t["name"]: t for t in out["tests"]}
    assert by["slow"]["prod"]["error"] == "time-out after 0.5 s"
    assert by["assert_stock"]["status"] == "compared"
    assert by["assert_stock"]["prod"]["failures"] == 2 and by["assert_stock"]["ci"]["failures"] == 0


def test_statement_timeout_added_to_key_value_dsn():
    out = testdiff.with_statement_timeout("host=db user=dbt password=s3cret dbname=x", 2)
    assert out == "host=db user=dbt password=s3cret dbname=x options='-c statement_timeout=2000'"


def test_statement_timeout_merges_into_existing_key_value_options():
    out = testdiff.with_statement_timeout("host=db options='-c search_path=a' dbname=x", 1.5)
    assert out == "host=db options='-c search_path=a -c statement_timeout=1500' dbname=x"
    assert out.count("options=") == 1


def test_statement_timeout_added_to_uri_dsn():
    out = testdiff.with_statement_timeout("postgresql://dbt:pw@db:5432/x?sslmode=require", 2)
    assert out == "postgresql://dbt:pw@db:5432/x?sslmode=require&options=-c%20statement_timeout%3D2000"


def test_statement_timeout_merges_into_existing_uri_options():
    out = testdiff.with_statement_timeout("postgresql://db/x?options=-c%20search_path%3Da", 2)
    assert out == "postgresql://db/x?options=-c%20search_path%3Da%20-c%20statement_timeout%3D2000"


def test_postgres_statement_timeout_is_reported_as_time_out():
    limit = testdiff.Limit(60, lambda: None)

    def boom():
        raise RuntimeError("Postgres error: canceling statement due to statement timeout")

    with pytest.raises(TimeoutError, match="time-out after 60 s"):
        limit.guard(boom)


def test_scrub_dsn_hides_password_of_dsn_with_timeout_option():
    dsn = testdiff.with_statement_timeout("host=db user=dbt password=s3cret dbname=x", 2)
    out = testdiff.scrub_dsn(f'Unable to connect at "{dsn}"', dsn)
    assert "s3cret" not in out


def test_late_timer_fire_does_not_interrupt_next_query():
    import threading

    calls: list[int] = []
    limit = testdiff.Limit(0.05, lambda: calls.append(1))
    assert limit.guard(lambda: "ok") == "ok"
    threading.Event().wait(0.15)
    assert calls == []
    with pytest.raises(TimeoutError):
        limit.guard(lambda: (threading.Event().wait(0.3), 1 / 0))
    assert calls == [1]
