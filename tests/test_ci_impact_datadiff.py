"""Data-diff engine: real SQL on DuckDB (same ANSI SQL the CI runner sends to PostgreSQL)."""
from __future__ import annotations

import duckdb
import pytest

from ci_impact import datadiff as D


@pytest.fixture()
def con():
    c = duckdb.connect(":memory:")
    c.execute("create schema prod; create schema ci")
    c.execute("create table prod.dim_item as select * from (values "
              "(1,'A','red',10.0),(2,'B','blue',20.0),(3,'C','green',30.0),(4,'D','red',40.0)) "
              "t(item_no,name,color,price)")
    # ci: row 2 changed colour, row 4 removed, row 5 added, price unchanged
    c.execute("create table ci.dim_item as select * from (values "
              "(1,'A','red',10.0),(2,'B','navy',20.0),(3,'C','green',30.0),(5,'E','red',50.0)) "
              "t(item_no,name,color,price)")
    yield c
    c.close()


def runner(con):
    def run(sql):
        cur = con.execute(sql)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]
    return run


def test_counts_and_per_column_change(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    assert r["status"] == "changed"
    assert (r["rows_prod"], r["rows_ci"]) == (4, 4)
    assert (r["rows_same"], r["rows_changed"], r["rows_added"], r["rows_removed"]) == (2, 1, 1, 1)
    cols = {c["name"]: c for c in r["columns"]}
    assert cols["color"]["status"] == "changed" and cols["color"]["changed_rows"] == 1
    assert cols["price"]["status"] == "same" and cols["price"]["changed_rows"] == 0
    assert cols["item_no"]["status"] == "key"
    # 3 rows shared by key, 1 differs → 66.67 % identical
    assert cols["color"]["pct_same"] == 66.67


def test_sample_rows_carry_old_and_new(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    by = {(x["kind"], x["key"]): x for x in r["rows"]}
    assert by[("changed", "2")]["cells"] == {"color": {"old": "blue", "new": "navy"}}
    assert by[("added", "5")]["cells"]["name"] == {"old": None, "new": "E"}
    assert by[("removed", "4")]["cells"]["name"] == {"old": "D", "new": None}


def test_identical_model(con):
    con.execute("create table ci.same_t as select * from prod.dim_item")
    con.execute("create table prod.same_t as select * from prod.dim_item")
    r = D.diff_model(runner(con), model="same_t", prod=("prod", "same_t"),
                     ci=("ci", "same_t"), primary_key="item_no", dialect="duckdb")
    assert r["status"] == "identical"
    assert r["rows_changed"] == r["rows_added"] == r["rows_removed"] == 0
    assert r["rows"] == []


def test_added_and_removed_columns_make_it_changed(con):
    con.execute("create table prod.t as select item_no, name, color from prod.dim_item")
    con.execute("create table ci.t as select item_no, name, price from prod.dim_item")
    r = D.diff_model(runner(con), model="t", prod=("prod", "t"), ci=("ci", "t"),
                     primary_key="item_no", dialect="duckdb")
    st = {c["name"]: c["status"] for c in r["columns"]}
    assert st["price"] == "added" and st["color"] == "removed"
    assert r["status"] == "changed" and r["rows_changed"] == 0


def test_type_change_is_detected_via_text_cast(con):
    con.execute("create table prod.ty as select 1 as id, 5 as v")
    con.execute("create table ci.ty as select 1 as id, '5' as v")
    r = D.diff_model(runner(con), model="ty", prod=("prod", "ty"), ci=("ci", "ty"),
                     primary_key="id", dialect="duckdb")
    c = {x["name"]: x for x in r["columns"]}["v"]
    assert c["status"] == "changed" and c["type_prod"] != c["type_ci"]
    assert r["status"] == "changed" and r["rows_changed"] == 0  # same text, new type


def test_new_model_has_no_prod_side(con):
    r = D.diff_model(runner(con), model="dim_item", prod=None, ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb")
    assert r["status"] == "new" and r["rows_ci"] == 4 and r["rows_added"] == 4 and r["rows_prod"] is None
    assert len(r["rows"]) == 4 and all(row["kind"] == "added" for row in r["rows"])


def test_missing_key_matches_rows_on_all_their_values(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key=None, dialect="duckdb")
    # row 2 changed colour (1 removed + 1 added), row 4 removed, row 5 added
    assert r["status"] == "changed" and r["matched_by"] == "row" and r["key"] is None and r["error"] is None
    assert (r["rows_same"], r["rows_changed"], r["rows_added"], r["rows_removed"]) == (2, 0, 2, 2)
    assert all(c["changed_rows"] is None for c in r["columns"])


def test_without_shared_columns_only_counts_are_compared(con):
    con.execute("create table prod.x as select 1 as a")
    con.execute("create table ci.x as select 1 as b")
    r = D.diff_model(runner(con), model="x", prod=("prod", "x"), ci=("ci", "x"),
                     primary_key=None, dialect="duckdb")
    assert r["status"] == "no_key" and "primary key" in r["error"] and "matched_by" not in r


@pytest.fixture()
def nokey(con):
    con.execute("create table prod.nk as select * from (values (1,'a'),(2,'b'),(3,'c')) t(id,v)")
    return con


def _nk(con, **kw):
    return D.diff_model(runner(con), model="nk", prod=("prod", "nk"), ci=("ci", "nk"),
                        primary_key=None, dialect="duckdb", **kw)


def test_no_key_same_rows_in_another_order_are_identical(nokey):
    nokey.execute("create table ci.nk as select * from prod.nk order by id desc")
    r = _nk(nokey)
    assert r["status"] == "identical" and r["matched_by"] == "row" and r["rows_same"] == 3


def test_no_key_one_changed_value_is_one_added_and_one_removed(nokey):
    nokey.execute("create table ci.nk as select id, case when id = 2 then 'B' else v end as v from prod.nk")
    r = _nk(nokey)
    assert r["status"] == "changed" and (r["rows_same"], r["rows_added"], r["rows_removed"]) == (2, 1, 1)


def test_no_key_partial_build_with_only_prod_rows_is_identical(nokey):
    nokey.execute("create table ci.nk as select * from prod.nk where id = 1")
    r = _nk(nokey, ci_partial=True)
    assert r["status"] == "identical" and (r["rows_same"], r["rows_prod_only"], r["rows_removed"]) == (1, 2, 0)


def test_no_key_partial_build_with_a_ci_only_row_is_changed(nokey):
    nokey.execute("create table ci.nk as select * from prod.nk where id = 1 union all select 9, 'z'")
    r = _nk(nokey, ci_partial=True)
    assert r["status"] == "changed" and (r["rows_added"], r["rows_prod_only"], r["rows_removed"]) == (1, 2, 0)


def test_no_key_duplicate_rows_count_as_a_multiset(nokey):
    nokey.execute("insert into prod.nk values (1, 'a')")
    nokey.execute("create table ci.nk as select distinct * from prod.nk")
    r = _nk(nokey)
    assert r["status"] == "changed" and (r["rows_same"], r["rows_added"], r["rows_removed"]) == (3, 0, 1)


def test_no_key_new_column_alone_adds_no_rows(nokey):
    nokey.execute("create table ci.nk as select *, 1 as extra from prod.nk")
    r = _nk(nokey)
    assert r["status"] == "changed" and (r["rows_same"], r["rows_added"], r["rows_removed"]) == (3, 0, 0)


def test_no_key_ignored_column_is_left_out_of_the_row_hash(nokey):
    nokey.execute("create table ci.nk as select *, now() as loaded_at from prod.nk")
    nokey.execute("alter table prod.nk add column loaded_at timestamp default timestamp '2026-01-01'")
    r = _nk(nokey, exclude_columns={"loaded_at": "build time — changes on every run"})
    assert r["status"] == "identical" and r["built"]["column"] == "loaded_at"


def test_no_key_real_type_change_makes_the_model_changed(nokey):
    nokey.execute("create table ci.nk as select cast(id as varchar) as id, v from prod.nk")
    r = _nk(nokey)
    assert r["rows_added"] == 0 and r["status"] == "changed"


def test_no_key_double_versus_decimal_follows_rounding(con):
    con.execute("create table prod.num as select cast(12.5 as double) as amt union all select 1.25")
    con.execute("create table ci.num as select cast(12.5 as decimal(18,2)) as amt union all select 1.25")
    kw = {"model": "num", "prod": ("prod", "num"), "ci": ("ci", "num"), "primary_key": None, "dialect": "duckdb"}
    assert D.diff_model(runner(con), round_decimals=4, **kw)["status"] == "identical"
    assert D.diff_model(runner(con), **kw)["status"] == "changed"


def test_no_key_large_tables_are_row_hash_sampled(con):
    con.execute("create table prod.big as select i % 50 as a, 'x' as b from range(2000) r(i)")
    con.execute("create table ci.big as select i % 50 as a, case when i < 1000 then 'x' else 'y' end as b "
                "from range(2000) r(i)")
    kw = {"model": "big", "prod": ("prod", "big"), "ci": ("ci", "big"), "primary_key": None, "dialect": "duckdb"}
    full = D.diff_model(runner(con), **kw)
    s = D.diff_model(runner(con), max_rows=100, sample_mod=3, **kw)
    assert full["sampled"] is None and (full["rows_same"], full["rows_added"], full["rows_removed"]) == (1000, 1000, 1000)
    assert s["sampled"] == {"keep_one_in": 3} and s["status"] == "changed"
    assert s["rows_same"] + s["rows_removed"] < 2000 and s["rows_same"] + s["rows_added"] < 2000
    # identical rows land in the sample on both sides together
    same = D.diff_model(runner(con), max_rows=100, sample_mod=3, model="big", prod=("prod", "big"),
                        ci=("prod", "big"), primary_key=None, dialect="duckdb")
    assert same["status"] == "identical" and same["rows_added"] == same["rows_removed"] == 0


def test_walk_skips_the_child_of_a_key_less_parent_that_is_identical_by_row(nokey):
    nokey.execute("create table ci.nk as select * from prod.nk order by id desc")
    nokey.execute("create table prod.child as select * from prod.nk")
    nokey.execute("create table ci.child as select * from prod.nk")
    block = D.build_datadiff_payload(
        runner(nokey), models={"nk", "child"}, edges=[{"from": "nk", "to": "child"}], modified={"nk"},
        relation_for=lambda m: (("prod", m), ("ci", m)), key_for=lambda m: None, dialect="duckdb")
    assert [m["model"] for m in block["models"]] == ["nk"] and block["models"][0]["status"] == "identical"
    assert block["skipped"] == [{"model": "child", "parents": ["nk"], "reason": "no parent changed"}]


def _walk_two(parent_res, child_diffed):
    def diff_one(m):
        if m == "p":
            return dict(parent_res, model="p")
        child_diffed.append(m)
        return {"model": m, "status": "identical"}
    return D.walk({"p", "c"}, [{"from": "p", "to": "c"}], {"p"}, diff_one)


def test_walk_diffs_the_child_of_a_sampled_key_less_parent_that_reads_identical():
    diffed = []
    out = _walk_two({"status": "identical", "matched_by": "row", "sampled": {"keep_one_in": 20}}, diffed)
    assert diffed == ["c"] and out["skipped"] == []


def test_walk_skips_the_child_of_a_sampled_keyed_parent_that_reads_identical():
    diffed = []
    out = _walk_two({"status": "identical", "matched_by": None, "key": "id", "sampled": {"keep_one_in": 20}}, diffed)
    assert diffed == [] and [s["model"] for s in out["skipped"]] == ["c"]


def test_no_key_hash_tells_apart_values_that_join_to_the_same_text(con):
    con.execute("create table prod.cl as select * from (values ('a|b','c'),(NULL,'x')) t(p,q)")
    con.execute("create table ci.cl as select * from (values ('a','b|c'),('\u2205','x')) t(p,q)")
    r = D.diff_model(runner(con), model="cl", prod=("prod", "cl"), ci=("ci", "cl"),
                     primary_key=None, dialect="duckdb")
    assert r["status"] == "changed" and (r["rows_same"], r["rows_added"], r["rows_removed"]) == (0, 2, 2)


def test_failing_row_query_leaves_no_row_match_and_keeps_the_error(con, monkeypatch):
    con.execute("create table prod.fq as select 1 as a")
    con.execute("create table ci.fq as select 1 as a")
    monkeypatch.setattr(D, "build_row_multiset_sql", lambda *a, **k: "select boom from nowhere")
    r = D.diff_model(runner(con), model="fq", prod=("prod", "fq"), ci=("ci", "fq"),
                     primary_key=None, dialect="duckdb")
    assert r["status"] == "error" and r["error"] and "matched_by" not in r


def test_declared_key_missing_from_ci_is_kept_when_rows_are_matched_on_values(con):
    con.execute("create table prod.dk as select * from (values (1,'a'),(2,'b')) t(item_no,v)")
    con.execute("create table ci.dk as select * from (values (1,'a'),(2,'b')) t(item_number,v)")
    r = D.diff_model(runner(con), model="dk", prod=("prod", "dk"), ci=("ci", "dk"),
                     primary_key="item_no", dialect="duckdb")
    assert r["matched_by"] == "row" and r["declared_key"] == "item_no" and r["key"] is None
    k = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb")
    assert "declared_key" not in k


def test_error_is_reported_not_raised(con):
    r = D.diff_model(runner(con), model="nope", prod=("prod", "nope"), ci=("ci", "nope"),
                     primary_key="id", dialect="duckdb")
    assert r["status"] == "error" and r["error"]


def test_composite_key(con):
    con.execute("create table prod.ck as select * from (values (1,'a',1),(1,'b',2)) t(x,y,v)")
    con.execute("create table ci.ck as select * from (values (1,'a',1),(1,'b',9)) t(x,y,v)")
    r = D.diff_model(runner(con), model="ck", prod=("prod", "ck"), ci=("ci", "ck"),
                     primary_key="x, y", dialect="duckdb")
    assert r["rows_changed"] == 1
    assert r["rows"][0]["key"] == "1 · b"


def test_large_tables_are_key_sampled(con):
    con.execute("create table prod.big as select range as id, range as v from range(2000)")
    con.execute("create table ci.big as select range as id, range + 1 as v from range(2000)")
    r = D.diff_model(runner(con), model="big", prod=("prod", "big"), ci=("ci", "big"),
                     primary_key="id", dialect="duckdb", max_rows=100, sample_mod=10)
    assert r["sampled"] == {"keep_one_in": 10}
    assert 0 < r["rows_changed"] < 2000
    assert r["rows_same"] == 0  # every sampled row differs by construction


def test_topo_order_parents_first():
    edges = [{"from": "a", "to": "b"}, {"from": "b", "to": "c"}, {"from": "a", "to": "c"}]
    assert D.topo_order({"a", "b", "c"}, edges) == ["a", "b", "c"]


def test_topo_order_never_drops_cycle_members():
    edges = [{"from": "a", "to": "b"}, {"from": "b", "to": "a"}]
    assert set(D.topo_order({"a", "b"}, edges)) == {"a", "b"}


def test_walk_skips_children_of_identical_parents():
    edges = [{"from": "a", "to": "b"}, {"from": "a", "to": "c"}, {"from": "c", "to": "d"}]
    status = {"a": "changed", "b": "identical", "c": "identical", "d": "changed"}
    seen = []

    def one(m):
        seen.append(m)
        return {"model": m, "status": status[m], "rows_changed": 0, "rows_added": 0,
                "rows_removed": 0}

    out = D.walk({"a", "b", "c", "d"}, edges, {"a"}, one)
    # b and c are diffed (parent a changed); d is skipped because c is identical
    assert seen == ["a", "b", "c"]
    assert [s["model"] for s in out["skipped"]] == ["d"]
    origin = {m["model"]: m["origin"] for m in out["models"]}
    assert origin == {"a": "own", "b": "inherited", "c": "inherited"}
    assert {m["model"]: m["inherited_from"] for m in out["models"]}["b"] == ["a"]


def test_walk_diffs_modified_model_even_if_parents_identical():
    out = D.walk({"a", "b"}, [{"from": "a", "to": "b"}], {"b"},
                 lambda m: {"model": m, "status": "identical", "rows_changed": 0,
                            "rows_added": 0, "rows_removed": 0})
    assert [m["model"] for m in out["models"]] == ["b"]
    assert out["skipped"][0]["model"] == "a"


def test_build_payload_summary(con):
    con.execute("create table prod.agg as select color, count(*) n from prod.dim_item group by 1")
    con.execute("create table ci.agg as select color, count(*) n from ci.dim_item group by 1")
    rels = {"dim_item": (("prod", "dim_item"), ("ci", "dim_item")),
            "agg": (("prod", "agg"), ("ci", "agg"))}
    out = D.build_datadiff_payload(
        runner(con), models={"dim_item", "agg"},
        edges=[{"from": "dim_item", "to": "agg"}], modified={"dim_item"},
        relation_for=lambda m: rels[m], key_for=lambda m: {"dim_item": "item_no", "agg": "color"}[m],
        dialect="duckdb")
    assert out["enabled"] and out["summary"]["diffed"] == 2
    agg = [m for m in out["models"] if m["model"] == "agg"][0]
    assert agg["origin"] == "inherited" and agg["inherited_from"] == ["dim_item"]
    assert agg["rows_added"] == 1  # 'navy' group appears


# ── duplicate keys, "became empty", column causes ───────────────────────────────


def test_identical_tables_with_a_duplicate_key_are_not_reported_as_changed(con):
    con.execute("create table prod.d as select * from (values (1,'a'),(2,'b'),(2,'b2'),(3,'c')) x(id,v)")
    con.execute("create table ci.d as select * from prod.d")
    r = D.diff_model(runner(con), model="d", prod=("prod", "d"), ci=("ci", "d"),
                     primary_key="id", dialect="duckdb")
    assert r["status"] == "identical"
    assert r["rows_changed"] == r["rows_added"] == r["rows_removed"] == 0


def test_duplicate_keys_are_left_out_when_something_else_differs(con):
    con.execute("create table prod.d as select * from (values (1,'a'),(2,'b'),(2,'b2'),(3,'c')) x(id,v)")
    con.execute("create table ci.d as select * from (values (1,'a'),(2,'b'),(2,'b2'),(3,'C')) x(id,v)")
    r = D.diff_model(runner(con), model="d", prod=("prod", "d"), ci=("ci", "d"),
                     primary_key="id", dialect="duckdb")
    assert r["dup_keys"] == {"prod": 1, "ci": 1}
    assert (r["rows_same"], r["rows_changed"], r["rows_added"], r["rows_removed"]) == (1, 1, 0, 0)  # key 2 left out


def test_duplicate_on_one_side_does_not_invent_added_or_removed_rows(con):
    con.execute("create table prod.d as select * from (values (1,'a'),(2,'b')) x(id,v)")
    con.execute("create table ci.d as select * from (values (1,'a'),(2,'b'),(2,'b')) x(id,v)")
    r = D.diff_model(runner(con), model="d", prod=("prod", "d"), ci=("ci", "d"),
                     primary_key="id", dialect="duckdb")
    assert r["dup_keys"] == {"prod": 0, "ci": 1}
    assert (r["rows_added"], r["rows_removed"], r["rows_changed"]) == (0, 0, 0)


def test_real_change_is_still_found_next_to_a_duplicate_key(con):
    con.execute("create table prod.d as select * from (values (1,'a'),(2,'b'),(2,'b2'),(3,'c')) x(id,v)")
    con.execute("create table ci.d as select * from (values (1,'A'),(2,'b'),(2,'b2'),(3,'c')) x(id,v)")
    r = D.diff_model(runner(con), model="d", prod=("prod", "d"), ci=("ci", "d"),
                     primary_key="id", dialect="duckdb")
    assert r["status"] == "changed" and r["rows_changed"] == 1 and r["dup_keys"]["prod"] == 1


def test_unique_keys_report_no_dup_block(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    assert r["dup_keys"] is None


def test_composite_duplicate_is_per_full_key(con):
    con.execute("create table prod.c as select * from (values (1,'a',1),(1,'b',2),(1,'b',3)) x(x,y,v)")
    con.execute("create table prod.c2 as select * from (values (1,'a',1),(1,'b',2),(1,'b',3),(2,'c',5)) x(x,y,v)")
    con.execute("create table ci.c2 as select * from (values (1,'a',1),(1,'b',2),(1,'b',3),(2,'c',6)) x(x,y,v)")
    r = D.diff_model(runner(con), model="c2", prod=("prod", "c2"), ci=("ci", "c2"),
                     primary_key="x, y", dialect="duckdb")
    assert r["dup_keys"] == {"prod": 1, "ci": 1}  # only (1,'b') repeats; (1,'a') and (2,'c') are unique
    assert r["rows_same"] == 1 and r["rows_changed"] == 1


@pytest.mark.parametrize("ci_ids, grown", [
    ((1, 1, 2, 3), 0), ((1, 1, 2), 0), ((1,) * 500 + (2, 3), 1), ((1, 2, 2, 3), 1), ((1, 1, 2, 3, None, None), 1)])
def test_partial_build_counts_keys_that_repeat_more_often_than_in_prod(con, ci_ids, grown):
    con.execute("create table prod.g as select * from (values (1),(1),(2),(3),(4),(4),(4)) x(id)")
    con.execute("create table ci.g (id int)")
    con.executemany("insert into ci.g values (?)", [(i,) for i in ci_ids])
    r = D.diff_model(runner(con), model="g", prod=("prod", "g"), ci=("ci", "g"),
                     primary_key="id", dialect="duckdb", ci_partial=True)
    assert r["dup_keys"] and r["dup_keys_grown"] == grown


def test_full_build_does_not_clear_a_change_inside_a_duplicate_key(con):
    con.execute("create table prod.f as select * from (values (1,1),(1,2),(2,5)) x(id,v)")
    con.execute("create table ci.f as select * from (values (1,1),(1,99),(2,5)) x(id,v)")
    r = D.diff_model(runner(con), model="f", prod=("prod", "f"), ci=("ci", "f"), primary_key="id", dialect="duckdb")
    assert r["status"] == "identical" and r["dup_keys"] == {"prod": 1, "ci": 1}
    assert "dup_keys_grown" not in r  # nothing grew, but the rows differ: the comment must report it


def test_walk_does_not_skip_children_of_a_model_with_duplicate_keys():
    def one(m):
        base = {"model": m, "rows_changed": 0, "rows_added": 0, "rows_removed": 0}
        return {**base, "status": "identical", "dup_keys": {"prod": 1, "ci": 0} if m == "a" else None}

    out = D.walk({"a", "b"}, [{"from": "a", "to": "b"}], {"a"}, one)
    assert [m["model"] for m in out["models"]] == ["a", "b"]  # b is checked, a's diff is not trustworthy


def test_values_that_become_null_or_sentinel_are_counted(con):
    con.execute("create table prod.s as select * from (values (1,'X'),(2,'Y'),(3,'Z'),(4,NULL),(5,'UNKNOWN'),(6,'W')) t(id,code)")
    con.execute("create table ci.s as select * from (values (1,'X'),(2,NULL),(3,'UNKNOWN'),(4,'N'),(5,'NONE'),(6,'N/A')) t(id,code)")
    r = D.diff_model(runner(con), model="s", prod=("prod", "s"), ci=("ci", "s"),
                     primary_key="id", dialect="duckdb")
    c = {x["name"]: x for x in r["columns"]}["code"]
    assert c["changed_rows"] == 5  # ids 2,3,4,5,6
    # 2: Y→NULL and 3: Z→UNKNOWN and 6: W→N/A become empty; 4 *leaves* NULL and
    # 5 goes UNKNOWN→NONE (empty → empty) — neither counts.
    assert c["to_empty"] == 3


def test_to_empty_is_zero_for_ordinary_changes(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    assert {x["name"]: x for x in r["columns"]}["color"]["to_empty"] == 0


def test_column_cause_points_at_the_changed_parent_column(con):
    rels = {"dim_item": (("prod", "dim_item"), ("ci", "dim_item"))}
    con.execute("create table prod.f as select item_no, color as shade from prod.dim_item")
    con.execute("create table ci.f as select item_no, color as shade from ci.dim_item")
    rels["f"] = (("prod", "f"), ("ci", "f"))
    edges = {"f": [{"output_column": "shade", "source_table": "dbt_prod_marts.dim_item",
                    "source_column": "color"},
                   {"output_column": "shade", "source_table": "dbt_prod_marts.dim_item",
                    "source_column": "price"}]}  # price did not change → not a cause
    out = D.build_datadiff_payload(
        runner(con), models={"dim_item", "f"}, edges=[{"from": "dim_item", "to": "f"}],
        modified={"dim_item"}, relation_for=lambda m: rels[m], key_for=lambda m: "item_no",
        dialect="duckdb", column_edges=edges)
    f = [m for m in out["models"] if m["model"] == "f"][0]
    shade = {c["name"]: c for c in f["columns"]}["shade"]
    assert shade["caused_by"] == ["dim_item.color"]


def test_column_without_matching_edge_has_no_cause(con):
    out = D.build_datadiff_payload(
        runner(con), models={"dim_item"}, edges=[], modified={"dim_item"},
        relation_for=lambda m: (("prod", "dim_item"), ("ci", "dim_item")),
        key_for=lambda m: "item_no", dialect="duckdb", column_edges={})
    assert all("caused_by" not in c for c in out["models"][0]["columns"])


# ── cheap hash check, rounding ───────────────────────────────────────────────────


def counting_runner(con):
    seen = []

    def run(sql):
        seen.append(sql)
        cur = con.execute(sql)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    run.seen = seen
    return run


def test_identical_tables_skip_the_join(con):
    con.execute("create table prod.same as select * from prod.dim_item")
    con.execute("create table ci.same as select * from prod.dim_item")
    run = counting_runner(con)
    r = D.diff_model(run, model="same", prod=("prod", "same"), ci=("ci", "same"),
                     primary_key="item_no", dialect="duckdb")
    assert r["status"] == "identical" and r["identical_by_hash"] is True
    assert r["rows_same"] == 4 and all(c["status"] in ("key", "same") for c in r["columns"])
    assert not any("full outer join" in q for q in run.seen)


def test_a_single_changed_value_defeats_the_hash_shortcut(con):
    con.execute("create table prod.one as select * from prod.dim_item")
    con.execute("create table ci.one as select * from prod.dim_item")
    con.execute("update ci.one set color = 'x' where item_no = 3")
    run = counting_runner(con)
    r = D.diff_model(run, model="one", prod=("prod", "one"), ci=("ci", "one"),
                     primary_key="item_no", dialect="duckdb")
    assert r["identical_by_hash"] is False and r["rows_changed"] == 1
    assert any("full outer join" in q for q in run.seen)


def test_row_order_does_not_matter_for_the_hash(con):
    con.execute("create table prod.o as select * from prod.dim_item order by item_no")
    con.execute("create table ci.o as select * from prod.dim_item order by item_no desc")
    r = D.diff_model(runner(con), model="o", prod=("prod", "o"), ci=("ci", "o"),
                     primary_key="item_no", dialect="duckdb")
    assert r["identical_by_hash"] is True


def test_a_swapped_pair_of_values_is_not_hidden_by_the_hash(con):
    con.execute("create table prod.sw as select * from (values (1,'a'),(2,'b')) x(id,v)")
    con.execute("create table ci.sw as select * from (values (1,'b'),(2,'a')) x(id,v)")
    r = D.diff_model(runner(con), model="sw", prod=("prod", "sw"), ci=("ci", "sw"),
                     primary_key="id", dialect="duckdb")
    assert r["identical_by_hash"] is False and r["rows_changed"] == 2


def test_float_noise_is_ignored_when_rounding_is_on(con):
    con.execute("create table prod.f as select * from (values (1, 0.3::double),(2, 5.0::double)) x(id,amt)")
    con.execute("create table ci.f as select * from (values (1, 0.1::double + 0.2::double),(2, 5.0::double)) x(id,amt)")
    off = D.diff_model(runner(con), model="f", prod=("prod", "f"), ci=("ci", "f"),
                       primary_key="id", dialect="duckdb")
    on = D.diff_model(runner(con), model="f", prod=("prod", "f"), ci=("ci", "f"),
                      primary_key="id", dialect="duckdb", round_decimals=4)
    assert off["rows_changed"] == 1 and on["rows_changed"] == 0 and on["status"] == "identical"


def test_rounding_still_reports_real_differences(con):
    con.execute("create table prod.f as select * from (values (1, 0.3::double)) x(id,amt)")
    con.execute("create table ci.f as select * from (values (1, 0.31::double)) x(id,amt)")
    r = D.diff_model(runner(con), model="f", prod=("prod", "f"), ci=("ci", "f"),
                     primary_key="id", dialect="duckdb", round_decimals=4)
    assert r["rows_changed"] == 1


def test_integer_columns_are_never_rounded(con):
    con.execute("create table prod.i as select * from (values (1, 9007199254740993::bigint)) x(id,n)")
    con.execute("create table ci.i as select * from (values (1, 9007199254740992::bigint)) x(id,n)")
    r = D.diff_model(runner(con), model="i", prod=("prod", "i"), ci=("ci", "i"),
                     primary_key="id", dialect="duckdb", round_decimals=4)
    assert r["rows_changed"] == 1


def test_generated_sql_parses_as_postgres():
    """No Postgres here: at least make sure the Postgres flavour of every statement is valid SQL."""
    sqlglot = pytest.importorskip("sqlglot")
    shared = D.Cmp({"color": True, "price": True}, {"price"}, 4, "postgres")
    for sql in (
        D.build_summary_sql("prod.t", "ci.t", ["item_no"], shared),
        D.build_sample_sql("prod.t", "ci.t", ["item_no"], shared, "changed", 10),
        f"select count(*) as n, sum({D._row_hash(['a', 'b'], 't', 'postgres')}) as h from prod.t t",
        f"select * from {D._without_dup_keys('prod.t', ['item_no'], ['prod.t', 'ci.t'])} z",
        D.build_row_multiset_sql('"prod"."t"', '"ci"."t"', shared, "postgres", 20),
    ):
        sqlglot.parse_one(sql, read="postgres")


# ── primary key detection ───────────────────────────────────────────────────────

from ci_impact.keys import detect_primary_key, key_resolver  # noqa: E402


def _test(attached, name, column=None, ns=None, kwargs=None):
    return {"resource_type": "test", "attached_node": attached, "column_name": column,
            "test_metadata": {"name": name, "namespace": ns, "kwargs": kwargs or {}}}


def _manifest(model, tests=(), **node):
    uid = "model.p.m"
    n = {"resource_type": "model", "name": model, "unique_id": uid, "columns": {}, "constraints": [], **node}
    return {"nodes": {uid: n, **{f"test.{i}": t for i, t in enumerate(tests)}}}


def test_key_from_model_constraint_wins_over_everything():
    m = _manifest("m", [_test("model.p.m", "unique", "other")],
                  constraints=[{"type": "primary_key", "columns": ["a", "b"]}],
                  columns={"c": {"constraints": [{"type": "primary_key"}]}})
    assert key_resolver(m, {})("m") == ("a, b", "model_constraint")


def test_key_from_column_constraints():
    m = _manifest("m", columns={"id": {"constraints": [{"type": "primary_key"}]}, "x": {}})
    assert key_resolver(m, {})("m") == ("id", "column_constraint")


def test_key_from_unique_test_picks_first_column_in_model_order():
    m = _manifest("m", [_test("model.p.m", "unique", "b"), _test("model.p.m", "unique", "a")],
                  columns={"a": {}, "b": {}})
    assert key_resolver(m, {})("m") == ("a", "unique_test")


def test_key_from_dbt_utils_combination_test():
    t = _test("model.p.m", "unique_combination_of_columns", ns="dbt_utils",
              kwargs={"combination_of_columns": ["day", "store"]})
    assert key_resolver(_manifest("m", [t]), {})("m") == ("day, store", "unique_combination_test")


def test_tests_of_other_models_and_other_namespaces_are_ignored():
    ts = [_test("model.p.other", "unique", "id"),
          _test("model.p.m", "unique", "id", ns="elementary"),
          _test("model.p.m", "unique_combination_of_columns", ns="other_pkg",
                kwargs={"combination_of_columns": ["x"]})]
    assert key_resolver(_manifest("m", ts), {})("m") == (None, None)


def test_explicit_meta_and_config_override_detection():
    m = _manifest("m", [_test("model.p.m", "unique", "id")], config={"meta": {"pr_impact_pk": "grain"}})
    assert key_resolver(m, {})("m") == ("grain", "meta")
    assert key_resolver(_manifest("m", [_test("model.p.m", "unique", "id")]), {"parity_keys": {"m": "k"}})("m") == ("k", "config")


def test_unsafe_column_names_are_not_used_as_keys():
    m = _manifest("m", [_test("model.p.m", "unique", "bad; drop")])
    assert key_resolver(m, {})("m") == (None, None)


def test_real_manifest_gets_a_key_for_almost_every_model():
    import json
    from pathlib import Path

    p = next((x for x in (Path("target/manifest.json"),
                          Path(__file__).resolve().parents[2] / "target/manifest.json",
                          Path("/Users/lasse/Documents/clients/vantilburg/vt-dbt/target/manifest.json")) if x.exists()), None)
    if p is None:
        pytest.skip("no compiled manifest on this machine")
    manifest = json.loads(p.read_text())
    resolve = key_resolver(manifest, {})
    names = [n["name"] for n in manifest["nodes"].values() if n["resource_type"] == "model"]
    keyed = [m for m in names if resolve(m)[0]]
    assert len(keyed) / len(names) > 0.5, (len(keyed), len(names))


def test_hash_shortcut_also_applies_when_rounding_is_on(con):
    con.execute("create table prod.rs as select * from prod.dim_item")
    con.execute("create table ci.rs as select * from prod.dim_item")
    r = D.diff_model(runner(con), model="rs", prod=("prod", "rs"), ci=("ci", "rs"),
                     primary_key="item_no", dialect="duckdb", round_decimals=4)
    assert r["identical_by_hash"] is True


# ── code behind the diff ────────────────────────────────────────────────────────

RAW_DIFF = """diff --git a/models/m.sql b/models/m.sql
index 1..2 100644
--- a/models/m.sql
+++ b/models/m.sql
@@ -1,3 +1,3 @@
 select
--- a comment that was deleted
-    a
+    b
"""


def test_clean_diff_drops_file_headers_but_keeps_deleted_sql_comments():
    out, cut = D.clean_sql_diff(RAW_DIFF)
    assert out.splitlines()[0].startswith("@@") and not cut
    assert "diff --git" not in out and "+++ b/models/m.sql" not in out
    assert "--- a comment that was deleted" in out  # a removed '-- …' line, not a header


def test_clean_diff_caps_very_long_diffs_and_handles_empty():
    out, cut = D.clean_sql_diff("@@ -1 +1 @@\n" + "\n".join(f"+l{i}" for i in range(D.MAX_DIFF_LINES + 50)))
    assert cut and len(out.splitlines()) == D.MAX_DIFF_LINES
    assert D.clean_sql_diff(None) == (None, False) and D.clean_sql_diff("not a diff") == (None, False)


def test_code_is_attached_to_models_and_to_changed_columns_only(con):
    rels = {"dim_item": (("prod", "dim_item"), ("ci", "dim_item"))}
    con.execute("create table prod.f as select item_no, color as shade, price from prod.dim_item")
    con.execute("create table ci.f as select item_no, color as shade, price from ci.dim_item")
    rels["f"] = (("prod", "f"), ("ci", "f"))
    edges = {"f": [{"output_column": "shade", "source_table": "dbt_prod_marts.dim_item",
                    "source_column": "color", "transformation": "derived",
                    "expression": "upper(color)"},
                   {"output_column": "price", "source_table": "dbt_prod_marts.dim_item",
                    "source_column": "price", "transformation": "passthrough", "expression": ""}]}
    out = D.build_datadiff_payload(
        runner(con), models={"dim_item", "f"}, edges=[{"from": "dim_item", "to": "f"}],
        modified={"dim_item"}, relation_for=lambda m: rels[m], key_for=lambda m: "item_no",
        dialect="duckdb", column_edges=edges,
        model_code={"dim_item": {"path": "models/dim_item.sql", "sql_diff": RAW_DIFF}})
    by = {m["model"]: m for m in out["models"]}
    assert by["dim_item"]["code"]["sql_diff"].startswith("@@")
    assert by["dim_item"]["code"]["path"] == "models/dim_item.sql"
    assert by["f"]["code"]["sql_diff"] is None  # not edited → no SQL change to show
    cols = {c["name"]: c for c in by["f"]["columns"]}
    assert cols["shade"]["code"] == {"kind": "derived", "expression": "upper(color)", "sources": ["dim_item.color"]}
    assert "code" not in cols["price"]  # price did not change → no code attached
    assert "code" not in cols["item_no"]


def test_long_expressions_are_truncated():
    block = {"models": [{"model": "m", "columns": [{"name": "c", "status": "changed"}]}]}
    D.annotate_code(block, {"m": [{"output_column": "c", "source_column": "x", "source_table": "t",
                                   "transformation": "derived", "expression": "x" * 5000}]}, {})
    assert len(block["models"][0]["columns"][0]["code"]["expression"]) == D.MAX_EXPR_CHARS


def test_new_file_diff_keeps_only_the_hunk():
    raw = """diff --git a/m.sql b/m.sql
new file mode 100644
index 0000000..abc
--- /dev/null
+++ b/m.sql
@@ -0,0 +1,2 @@
+select 1
+from t
"""
    out, cut = D.clean_sql_diff(raw)
    assert out == "@@ -0,0 +1,2 @@\n+select 1\n+from t" and not cut


def test_full_sql_is_only_attached_when_there_is_no_diff_and_is_capped():
    block = {"models": [{"model": "a", "columns": []}, {"model": "b", "columns": []}]}
    D.annotate_code(block, {}, {
        "a": {"path": "a.sql", "sql_diff": RAW_DIFF, "sql": "select 1"},
        "b": {"path": "b.sql", "sql_diff": None, "sql": "x" * (D.MAX_SQL_CHARS + 10)},
    })
    a, b = (m["code"] for m in block["models"])
    assert a["sql"] is None and a["sql_diff"]            # the diff already says it
    assert len(b["sql"]) == D.MAX_SQL_CHARS and b["sql_truncated"] is True


def test_a_model_without_a_ci_relation_is_an_error_row_not_a_crash(con):
    def relation_for(m):
        if m == "missing":
            raise RuntimeError("not built in slim-CI (no CI relation) — cannot diff")
        return ("prod", "dim_item"), ("ci", "dim_item")

    out = D.build_datadiff_payload(
        runner(con), models={"dim_item", "missing"}, edges=[{"from": "dim_item", "to": "missing"}],
        modified={"dim_item", "missing"}, relation_for=relation_for, key_for=lambda m: "item_no", dialect="duckdb")
    by = {m["model"]: m for m in out["models"]}
    assert by["missing"]["status"] == "error" and "not built" in by["missing"]["error"]
    assert by["dim_item"]["status"] == "changed"  # the other model is still diffed
    assert out["summary"]["errors"] == 1


# ── ignored (volatile) columns ──────────────────────────────────────────────────


@pytest.mark.parametrize("sql,expected", [
    ("select current_timestamp as modified_at from t", ["modified_at"]),
    ("select now() as loaded, 1 as x", ["loaded"]),
    ("select CURRENT_TIMESTAMP::timestamp as ts, clock_timestamp() AS built", ["built", "ts"]),
    ("select current_timestamp(0) as t0", ["t0"]),
    ("select max(current_timestamp) as m", []),        # not a plain build-time column
    ("select my_now() as z, xcurrent_timestamp as y", []),   # only the real functions, not look-alikes
    ("select order_date as modified_at from t", []),   # a real source column of that name
    ("-- current_timestamp as note\\nselect 1 as a", ["note"]),  # commented text is still text: harmless, listed
    (None, []),
])
def test_volatile_columns_are_found_in_sql(sql, expected):
    assert D.volatile_columns(sql) == expected


def test_a_build_time_column_does_not_hide_the_real_diff(con):
    con.execute("create table prod.v as select i as id, 'a' as v, timestamp '2026-01-01' as modified_at from range(1,101) t(i)")
    con.execute("create table ci.v as select i as id, case when i <= 7 then 'b' else 'a' end as v, now()::timestamp as modified_at from range(1,101) t(i)")
    plain = D.diff_model(runner(con), model="v", prod=("prod", "v"), ci=("ci", "v"), primary_key="id", dialect="duckdb")
    ign = D.diff_model(runner(con), model="v", prod=("prod", "v"), ci=("ci", "v"), primary_key="id", dialect="duckdb",
                       exclude_columns={"modified_at": "build time — changes on every run"})
    assert plain["rows_changed"] == 100 and plain["rows_same"] == 0      # the noise
    assert ign["rows_changed"] == 7 and ign["rows_same"] == 93            # the truth
    st = {c["name"]: c for c in ign["columns"]}
    assert st["modified_at"]["status"] == "ignored" and "build time" in st["modified_at"]["reason"]
    assert st["v"]["changed_rows"] == 7


def test_ignored_column_alone_makes_tables_identical(con):
    con.execute("create table prod.w as select i as id, 'a' as v, timestamp '2026-01-01' as modified_at from range(1,51) t(i)")
    con.execute("create table ci.w as select i as id, 'a' as v, now()::timestamp as modified_at from range(1,51) t(i)")
    r = D.diff_model(runner(con), model="w", prod=("prod", "w"), ci=("ci", "w"), primary_key="id", dialect="duckdb",
                     exclude_columns={"modified_at": "build time"})
    assert r["status"] == "identical" and r["identical_by_hash"] is True and r["rows_same"] == 50
    assert {c["name"]: c["status"] for c in r["columns"]}["modified_at"] == "ignored"


def test_ignoring_a_column_that_does_not_exist_is_harmless(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", exclude_columns={"no_such_column": "x"})
    assert r["rows_changed"] == 1


def test_a_key_column_cannot_be_ignored_into_a_crash(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", exclude_columns={"item_no": "oops"})
    assert r["status"] == "changed" and r["matched_by"] == "row"  # key ignored → rows matched on values


def test_changed_column_lists_old_to_new_value_counts(con):
    con.execute("update prod.dim_item set color = 'red' where item_no = 3")  # 3: red → green, 2: blue → navy
    con.execute("update prod.dim_item set color = 'red' where item_no = 2")  # 2: red → navy
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    color = {c["name"]: c for c in r["columns"]}["color"]
    assert sorted((t["old"], t["new"], t["rows"]) for t in color["transitions"]) == [
        ("red", "green", 1), ("red", "navy", 1)]
    assert "transitions" not in {c["name"]: c for c in r["columns"]}["price"]


def test_transitions_are_capped_to_the_most_common_pairs(con):
    con.execute("create table prod.t as select i as id, 'a' as v from range(10) r(i)")
    con.execute("create table ci.t as select i as id, 'v' || cast(i as varchar) as v from range(10) r(i)")
    r = D.diff_model(runner(con), model="t", prod=("prod", "t"), ci=("ci", "t"),
                     primary_key="id", dialect="duckdb")
    assert len({c["name"]: c for c in r["columns"]}["v"]["transitions"]) == D.TRANSITIONS_PER_COLUMN


def test_changed_column_carries_a_before_after_profile(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    cols = {c["name"]: c for c in r["columns"]}
    prof = cols["color"]["profile"]
    # Profiled over the rows both sides share by key: the row only one side has is left out.
    assert prof["prod"]["n"] == prof["ci"]["n"] == r["rows_same"] + r["rows_changed"]
    assert prof["basis"] == "matched"
    assert "profile" not in cols["price"]


def test_boolean_and_number_profiles(con):
    con.execute("create table prod.b as select i as id, i < 8 as flag, i * 1.5 as amt from range(10) r(i)")
    con.execute("create table ci.b as select i as id, i < 2 as flag, i * 2.0 as amt from range(10) r(i)")
    r = D.diff_model(runner(con), model="b", prod=("prod", "b"), ci=("ci", "b"), primary_key="id", dialect="duckdb")
    cols = {c["name"]: c for c in r["columns"]}
    assert (cols["flag"]["profile"]["prod"]["true"], cols["flag"]["profile"]["ci"]["true"]) == (8, 2)
    assert cols["amt"]["profile"]["prod"]["sm"] == 67.5 and cols["amt"]["profile"]["ci"]["sm"] == 90.0


def test_build_time_of_both_sides_is_read_from_the_ignored_column(con):
    con.execute("alter table prod.dim_item add column loaded_at timestamp default timestamp '2026-10-01 00:00:00'")
    con.execute("alter table ci.dim_item add column loaded_at timestamp default timestamp '2026-11-01 08:30:00'")
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb",
                     exclude_columns={"loaded_at": "build time — changes on every run"})
    assert r["built"] == {"column": "loaded_at", "prod": "2026-10-01T00:00:00", "ci": "2026-11-01T08:30:00"}


def test_build_time_is_none_without_a_build_column(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"),
                     ci=("ci", "dim_item"), primary_key="item_no", dialect="duckdb")
    assert r["built"] is None


def test_row_hash_postgres_avoids_100_arg_limit():
    expr = D._row_hash([f"c{i}" for i in range(120)], "t", "postgres")
    assert "concat_ws('|', VARIADIC array[" in expr
    assert 'cast(t."c119" as text)' in expr and "length(" in expr


def test_enrich_datadiff_duckdb_with_prod_cache(tmp_path):
    from ci_impact.enrich_datadiff import build as build_datadiff

    ci_db = tmp_path / "ci.duckdb"
    prod_db = tmp_path / "prod_cache.duckdb"

    c_ci = duckdb.connect(str(ci_db))
    c_ci.execute("create schema dbt_local_marts")
    c_ci.execute("create table dbt_local_marts.dim_item (item_no int, brand varchar)")
    c_ci.execute("insert into dbt_local_marts.dim_item values (1, 'Nike'), (2, 'Puma'), (3, 'New')")
    c_ci.execute("create table dbt_local_marts.dim_new (id int, label varchar)")
    c_ci.execute("insert into dbt_local_marts.dim_new values (10, 'fresh')")
    c_ci.close()

    c_prod = duckdb.connect(str(prod_db))
    c_prod.execute("create schema dbt_prod_marts")
    c_prod.execute("create table dbt_prod_marts.dim_item (item_no int, brand varchar)")
    c_prod.execute("insert into dbt_prod_marts.dim_item values (1, 'Nike'), (2, 'Adidas')")
    c_prod.close()

    baseline = {
        "metadata": {"adapter_type": "postgres"},
        "nodes": {
            "model.dwh.dim_item": {
                "resource_type": "model",
                "name": "dim_item",
                "schema": "dbt_prod_marts",
                "relation_name": '"vantilburg_dwh"."dbt_prod_marts"."dim_item"',
                "meta": {"primary_key": "item_no"},
            }
        },
    }
    current = {
        "metadata": {"adapter_type": "duckdb"},
        "nodes": {
            "model.dwh.dim_item": {
                "resource_type": "model",
                "name": "dim_item",
                "schema": "dbt_local_marts",
                "relation_name": '"ci"."dbt_local_marts"."dim_item"',
                "constraints": [{"type": "primary_key", "columns": ["item_no"]}],
            },
            "model.dwh.dim_new": {
                "resource_type": "model",
                "name": "dim_new",
                "schema": "dbt_local_marts",
                "relation_name": '"ci"."dbt_local_marts"."dim_new"',
                "constraints": [{"type": "primary_key", "columns": ["id"]}],
            },
        },
    }
    payload = {
        "dag_models": ["dim_item", "dim_new"],
        "model_edges": [],
        "modified": ["dim_item", "dim_new"],
        "models": [{"name": "dim_item"}, {"name": "dim_new"}],
    }

    res = build_datadiff(
        payload,
        pr="1427",
        baseline=baseline,
        current=current,
        dsn=None,
        duckdb_path=ci_db,
        prod_duckdb_path=prod_db,
    )
    assert res["enabled"] is True
    by_model = {m["model"]: m for m in res["models"]}
    assert by_model["dim_item"]["status"] == "changed"
    assert by_model["dim_item"]["rows_changed"] == 1
    assert by_model["dim_item"]["rows_added"] == 1
    assert by_model["dim_item"]["rows_removed"] == 0
    assert by_model["dim_new"]["status"] == "new"


# --- CI builds only part of the data (dbt --sample) -------------------------------------

@pytest.fixture()
def partial(con):
    """prod holds 6 rows; the CI build only rows 1-3, identical to prod."""
    con.execute("create table prod.fct as select * from (values "
                "(1,10.0),(2,20.0),(3,30.0),(4,40.0),(5,50.0),(6,60.0)) t(id,amt)")
    con.execute("create table ci.fct as select * from prod.fct where id <= 3")
    return con


def test_partial_ci_build_counts_prod_only_rows_apart(partial):
    r = D.diff_model(runner(partial), model="fct", prod=("prod", "fct"), ci=("ci", "fct"),
                     primary_key="id", dialect="duckdb", ci_partial=True)
    assert r["status"] == "identical"
    assert (r["rows_same"], r["rows_removed"], r["rows_prod_only"]) == (3, 0, 3)
    assert not [x for x in r["rows"] if x["kind"] == "removed"]


def test_without_partial_flag_missing_rows_stay_removed(partial):
    r = D.diff_model(runner(partial), model="fct", prod=("prod", "fct"), ci=("ci", "fct"),
                     primary_key="id", dialect="duckdb")
    assert r["status"] == "changed" and (r["rows_removed"], r["rows_prod_only"]) == (3, 0)


def test_partial_build_still_reports_a_change_in_the_rows_it_built(partial):
    partial.execute("update ci.fct set amt = 99 where id = 2")
    r = D.diff_model(runner(partial), model="fct", prod=("prod", "fct"), ci=("ci", "fct"),
                     primary_key="id", dialect="duckdb", ci_partial=True)
    assert r["status"] == "changed" and r["rows_changed"] == 1 and r["rows_prod_only"] == 3


def test_partial_build_without_key_counts_prod_only_rows_apart(partial):
    r = D.diff_model(runner(partial), model="fct", prod=("prod", "fct"), ci=("ci", "fct"),
                     primary_key=None, dialect="duckdb", ci_partial=True)
    assert r["status"] == "identical" and (r["rows_same"], r["rows_removed"], r["rows_prod_only"]) == (3, 0, 3)


def test_double_versus_decimal_with_equal_values_is_no_change(con):
    con.execute("create table prod.num as select 1 as id, cast(12.5 as double) as amt")
    con.execute("create table ci.num as select 1 as id, cast(12.5 as decimal(18,2)) as amt")
    r = D.diff_model(runner(con), model="num", prod=("prod", "num"), ci=("ci", "num"),
                     primary_key="id", dialect="duckdb", round_decimals=4)
    c = {x["name"]: x for x in r["columns"]}["amt"]
    assert r["status"] == "identical" and c["status"] == "same" and c["type_changed"]


def test_double_versus_decimal_without_key_is_changed_without_rounding_same_with():
    ci, prod = {"amt": "DECIMAL(18,2)"}, {"amt": "DOUBLE"}
    assert D._schema_only_columns(ci, prod)[0]["status"] == "changed"
    assert D._schema_only_columns(ci, prod, None, 4)[0]["status"] == "same"


def test_row_matched_double_versus_decimal_without_rounding_makes_model_changed(con):
    con.execute("create table prod.num as select 1 as id, cast(12.5 as double) as amt")
    con.execute("create table ci.num as select 1 as id, cast(12.5 as decimal(18,2)) as amt")
    kw = dict(model="num", prod=("prod", "num"), ci=("ci", "num"), primary_key=None, dialect="duckdb")
    r = D.diff_model(runner(con), **kw)
    assert r["matched_by"] == "row" and {c["name"]: c for c in r["columns"]}["amt"]["status"] == "changed" and r["status"] == "changed"
    r = D.diff_model(runner(con), round_decimals=4, **kw)
    assert {c["name"]: c for c in r["columns"]}["amt"]["status"] == "same" and r["status"] == "identical"


def _added_column_parent(m):
    if m == "fct":
        return {"model": m, "status": "changed", "rows_changed": 0, "rows_added": 0, "rows_removed": 0,
                "columns": [{"name": "id", "status": "key"}, {"name": "doc_type", "status": "added"}]}
    return {"model": m, "status": "changed", "rows_changed": 5, "rows_added": 0, "rows_removed": 0, "columns": []}


def _walk_children(sql_by_child):
    edges = [{"from": "fct", "to": c} for c in sql_by_child]
    reads = D.column_reads({}, sql_by_child)
    return D.walk({"fct", *sql_by_child}, edges, {"fct"}, _added_column_parent, reads=reads)


def test_child_that_does_not_read_a_new_parent_column_is_skipped():
    out = _walk_children({"agg": "select id, sum(amt) from {{ ref('fct') }} group by id"})
    assert [m["model"] for m in out["models"]] == ["fct"]
    assert out["skipped"][0]["reason"] == "parent only added columns this model does not read"


def test_child_that_filters_on_the_new_column_is_diffed():
    out = _walk_children({"agg": "select id from {{ ref('fct') }} where doc_type = 2"})
    assert "agg" in [m["model"] for m in out["models"]]


@pytest.mark.parametrize("sql", [
    "select * from {{ ref('fct') }}",
    'select f.* from "db"."marts"."fct" as f',
    "select *, current_timestamp as built_at from {{ ref('fct') }}",
    "select distinct * from {{ ref('fct') }}",
    "select * exclude (a) from {{ ref('fct') }}",
    "select * replace (1 as a) from \"db\".\"m\".\"fct\"",
    "select fct.* from fct",
    'select "db"."m"."fct".* from "db"."m"."fct"',
    "select * from {{ ref('pkg', 'fct') }}",
    "select {{ dbt_utils.star(from=ref('fct')) }} from {{ ref('fct') }}",
    None,  # no SQL: unknown, so diff it
])
def test_child_that_may_read_every_parent_column_is_diffed(sql):
    out = _walk_children({"agg": sql})
    assert "agg" in [m["model"] for m in out["models"]]


def test_star_over_a_cte_does_not_count_as_reading_the_parent():
    sql = "with f as (select id from {{ ref('fct') }}) select * from f"
    out = _walk_children({"agg": sql})
    assert [m["model"] for m in out["models"]] == ["fct"]


def test_a_parent_with_changed_rows_always_cascades():
    out = D.walk({"p", "c"}, [{"from": "p", "to": "c"}], {"p"},
                 lambda m: {"model": m, "status": "changed", "rows_changed": 1, "rows_added": 0,
                            "rows_removed": 0, "columns": [{"name": "x", "status": "added"}]},
                 reads=lambda c, p: set())
    assert [m["model"] for m in out["models"]] == ["p", "c"]


def test_build_payload_marks_partial_and_sums_prod_only(partial):
    block = D.build_datadiff_payload(
        runner(partial), models={"fct"}, edges=[], modified={"fct"},
        relation_for=lambda m: (("prod", "fct"), ("ci", "fct")), key_for=lambda m: "id",
        dialect="duckdb", ci_partial=True)
    assert block["ci_partial"] is True and block["summary"]["rows_prod_only"] == 3
    assert block["summary"]["rows_removed"] == 0


@pytest.mark.parametrize("sql", [
    "with final as (select id from {{ ref('fct') }}) select * from final",
    "select id, (select max(x) from {{ ref('fct') }}) from other where 1 = 1",
])
def test_star_not_taken_from_the_parent_is_not_a_read(sql):
    assert not D._star_from(sql, "fct")


@pytest.mark.parametrize("sql, expected", [
    ("select *, extract(year from d) as y from {{ ref('fct') }}", True),
    ("select *, (a is distinct from b) as ch from {{ ref('fct') }}", True),
    ("select *, (select max(x) from t) as m from {{ ref('fct') }}", True),
    ("select * -- from here\n from {{ ref('fct') }}", True),
    ("select *, 'a;b' as s from {{ ref('fct') }}", True),
    ("select * from final union all select * from {{ ref('fct') }}", True),
    ("select * from final f join {{ ref('fct') }} g using(id)", True),
    ("select *\n, 1 as x\nfrom {{ ref('fct') }}", True),
    ("select a.*, b.id from {{ ref('fct') }} a join x b on 1=1", True),
    ("select b.*, a.id from {{ ref('fct') }} a join x b on 1=1", False),
    ("select * from {{ ref('fct') }} qualify row_number() over () = 1", True),
    ("select distinct * exclude (x) from {{ ref('fct') }}", True),
    ("select distinct on (a, b) * from {{ ref('fct') }} order by a, b", True),
    ("with c as (select id from {{ ref('fct') }}) select distinct on (a, b) * from c", False),
    ("with a as (select id from {{ ref('fct') }}) select * from final", False),
    ("select fct.amt * 2 as y from {{ ref('fct') }}", False),
    ("select count(*) from {{ ref('fct') }}", False),
    ("with a as (select * from final) select id from {{ ref('fct') }}", False),
    ("select * from (select id from {{ ref('fct') }}) t", False),
])
def test_star_from_structural_cases(sql, expected):
    assert D._star_from(sql, "fct") is expected


def test_star_from_parent_found_by_its_alias_in_compiled_sql():
    out = D.walk({"fct", "agg"}, [{"from": "fct", "to": "agg"}], {"fct"}, _added_column_parent,
                 reads=D.column_reads({}, {"agg": ['select * from "db"."s"."fct_sales"', "select id from {{ ref('fct') }}"]},
                                      {"fct": ("fct_sales",)}))
    assert "agg" in [m["model"] for m in out["models"]]


def test_star_from_an_alias_is_missed_without_the_relation_name():
    assert not D._star_from('select * from "db"."s"."fct_sales"', "fct")
    assert D._star_from('select * from "db"."s"."fct_sales"', "fct", ("fct_sales",))


def test_double_versus_decimal_without_round_decimals_is_a_type_change(con):
    con.execute("create table prod.num as select 1 as id, cast(12.5 as double) as amt where false")
    con.execute("create table ci.num as select 1 as id, cast(12.5 as decimal(18,2)) as amt where false")
    r = D.diff_model(runner(con), model="num", prod=("prod", "num"), ci=("ci", "num"),
                     primary_key="id", dialect="duckdb")
    assert r["status"] == "changed" and r["rows_changed"] == 0


def test_fractional_type_change_without_key_is_flagged_but_not_a_schema_change():
    cols = D._schema_only_columns({"amt": "DECIMAL(18,0)", "id": "INT"}, {"amt": "DECIMAL(18,2)", "id": "INT"}, None, 4)
    amt, ident = cols
    assert amt["status"] == "same" and amt["type_changed"] is True and "type_changed" not in ident


def _prod_only_parent(m):
    if m == "fct":
        return {"model": m, "status": "identical", "rows_changed": 0, "rows_added": 0, "rows_removed": 0,
                "rows_prod_only": 5, "columns": []}
    return {"model": m, "status": "identical", "rows_changed": 0, "rows_added": 0, "rows_removed": 0, "columns": []}


def test_skipped_child_of_modified_parent_with_prod_only_rows_carries_a_flag():
    out = D.walk({"fct", "agg"}, [{"from": "fct", "to": "agg"}], {"fct"}, _prod_only_parent)
    assert [m["model"] for m in out["models"]] == ["fct"]
    assert out["skipped"] == [{"model": "agg", "parents": ["fct"], "reason": "no parent changed",
                               "parent_prod_only": ["fct"]}]


def test_skipped_child_of_unmodified_parent_has_no_prod_only_flag():
    def diff(m):
        res = _prod_only_parent(m)
        res["status"] = "changed" if m == "root" else "identical"
        res["rows_changed"] = 1 if m == "root" else 0
        res["rows_prod_only"] = 5 if m == "fct" else 0
        return res
    edges = [{"from": "root", "to": "fct"}, {"from": "fct", "to": "agg"}]
    out = D.walk({"root", "fct", "agg"}, edges, {"root"}, diff)
    assert [m["model"] for m in out["models"]] == ["root", "fct"]
    assert out["skipped"] == [{"model": "agg", "parents": ["fct"], "reason": "no parent changed"}]


def test_partial_values_warning_only_when_partial_and_rows_changed(partial):
    partial.execute("update ci.fct set amt = 99 where id = 2")

    def build(flag):
        return D.build_datadiff_payload(
            runner(partial), models={"fct"}, edges=[], modified={"fct"},
            relation_for=lambda m: (("prod", "fct"), ("ci", "fct")), key_for=lambda m: "id",
            dialect="duckdb", ci_partial=flag)["models"][0]
    assert build(True)["partial_values_warning"] is True
    assert "partial_values_warning" not in build(False)
    partial.execute("update ci.fct set amt = 20 where id = 2")
    assert "partial_values_warning" not in build(True)


def test_where_limits_both_sides(con):
    """Only the filtered rows are compared: the red items (1, 4, 5) leave out the colour change of item 2."""
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", where="color = 'red'")
    assert r["where"] == "color = 'red'"
    assert (r["rows_prod"], r["rows_ci"]) == (2, 2)
    assert (r["rows_same"], r["rows_changed"], r["rows_added"], r["rows_removed"]) == (1, 0, 1, 1)
    assert {(x["kind"], x["key"]) for x in r["rows"]} == {("added", "5"), ("removed", "4")}


def test_where_with_sampling_and_without_key(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", where="item_no <= 3", max_rows=0, sample_mod=1)
    assert r["sampled"] == {"keep_one_in": 1}
    assert (r["rows_same"], r["rows_changed"], r["rows_added"], r["rows_removed"]) == (2, 1, 0, 0)
    nk = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                      primary_key=None, dialect="duckdb", where="item_no <= 3")
    assert (nk["rows_same"], nk["rows_added"], nk["rows_removed"]) == (2, 1, 1)


def test_where_on_new_model(con):
    r = D.diff_model(runner(con), model="dim_item", prod=None, ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", where="item_no > 2")
    assert r["rows_ci"] == 2 and {x["key"] for x in r["rows"]} == {"3", "5"}


def test_where_with_real_sampling_is_consistent(con):
    kw = {"model": "dim_item", "prod": ("prod", "dim_item"), "ci": ("ci", "dim_item"),
          "primary_key": "item_no", "dialect": "duckdb", "where": "item_no <= 4", "max_rows": 0}
    r = D.diff_model(runner(con), sample_mod=2, **kw)
    assert r["sampled"] == {"keep_one_in": 2}
    assert (r["rows_prod"], r["rows_ci"]) == (4, 3)
    assert r["rows_same"] + r["rows_changed"] + r["rows_added"] + r["rows_removed"] <= 4


def test_blank_where_means_no_filter(con):
    for w in ("", "   "):
        r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                         primary_key="item_no", dialect="duckdb", where=w)
        assert r["where"] is None and (r["rows_prod"], r["rows_ci"]) == (4, 4)


def test_where_matching_nothing_is_an_error_not_identical(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", where="item_no > 99")
    assert r["status"] == "error" and r["identical_by_hash"] is False
    assert "matched no rows" in r["error"]


def test_where_on_column_missing_in_prod_names_the_side(con):
    con.execute("alter table ci.dim_item add column extra int default 1")
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", where="extra = 1")
    assert r["status"] == "error"
    assert r["error"].startswith("where filter fails on prod")
    assert r["rows_ci"] == 4 and r["rows_prod"] is None


def test_unlocatable_model_result_has_where_key():
    def boom(m):
        raise KeyError(m)
    r = D.build_datadiff_payload(lambda sql: [], models={"x"}, edges=[], modified={"x"},
                                 relation_for=boom, key_for=lambda m: "id", dialect="duckdb")["models"][0]
    assert r["status"] == "error" and r["where"] is None


def _flip_con():
    c = duckdb.connect(":memory:")
    c.execute("create schema prod; create schema ci")
    c.execute("create table prod.t as select * from (values (41,false,'a'),(42,true,'b'),(43,false,'c')) "
              "t(id,is_voucher,note)")
    # 42 flips true -> false; 43 flips false -> true (matches only in CI)
    c.execute("create table ci.t as select * from (values (41,false,'a'),(42,false,'b'),(43,true,'c')) "
              "t(id,is_voucher,note)")
    return c


def test_where_row_whose_filtered_column_flips_is_changed_not_removed_or_added():
    c = _flip_con()
    r = D.diff_model(runner(c), model="t", prod=("prod", "t"), ci=("ci", "t"), primary_key="id",
                     dialect="duckdb", where="is_voucher")
    assert (r["rows_prod"], r["rows_ci"]) == (2, 2)
    assert (r["rows_changed"], r["rows_removed"], r["rows_added"], r["rows_same"]) == (2, 0, 0, 0)
    assert r["status"] == "changed"
    only_ci = D.diff_model(runner(c), model="t", prod=("prod", "t"), ci=("ci", "t"), primary_key="id",
                           dialect="duckdb", where="id = 43 and is_voucher")
    assert (only_ci["rows_changed"], only_ci["rows_added"], only_ci["rows_removed"]) == (1, 0, 0)
    c.close()


def test_where_by_key_with_composite_key_and_sampling():
    c = _flip_con()
    c.execute("create table prod.m as select id as a, note as b, is_voucher from prod.t")
    c.execute("create table ci.m as select id as a, note as b, is_voucher from ci.t")
    r = D.diff_model(runner(c), model="m", prod=("prod", "m"), ci=("ci", "m"), primary_key="a, b",
                     dialect="duckdb", where="is_voucher", max_rows=0, sample_mod=1)
    assert (r["rows_changed"], r["rows_removed"], r["rows_added"]) == (2, 0, 0)
    c.close()


def test_where_row_whose_filtered_column_becomes_null_is_changed_not_removed():
    c = duckdb.connect(":memory:")
    c.execute("create schema prod; create schema ci")
    c.execute("create table prod.t as select * from (values (1,'red'),(2,'red'),(3,'blue')) t(id,color)")
    c.execute("create table ci.t as select * from (values (1,'red'),(2,null),(3,'blue')) t(id,color)")
    r = D.diff_model(runner(c), model="t", prod=("prod", "t"), ci=("ci", "t"), primary_key="id",
                     dialect="duckdb", where="color = 'red'")
    assert (r["rows_prod"], r["rows_ci"]) == (2, 2)
    assert (r["rows_changed"], r["rows_removed"], r["rows_added"]) == (1, 0, 0)
    c.close()


def test_by_key_sql_is_a_union_of_two_branches_not_an_or_in_subselect():
    sql = D._by_key(("ci", "t"), ("prod", "t"), ["a", "b"], "f = 1")
    assert sql.count("union all") == 1 and "is not true" in sql
    assert ") or (" not in sql
    first, second = sql.split("union all")
    assert " in (select" not in first and " in (select" in second


def test_where_missing_table_keeps_the_real_error(con):
    r = D.diff_model(runner(con), model="dim_item", prod=("prod", "dim_item"), ci=("ci", "nope"),
                     primary_key="item_no", dialect="duckdb", where="item_no > 0")
    assert r["status"] == "error"
    assert "where filter fails" not in r["error"] and "nope" in r["error"]


def test_where_matching_nothing_on_new_model_is_an_error(con):
    r = D.diff_model(runner(con), model="dim_item", prod=None, ci=("ci", "dim_item"),
                     primary_key="item_no", dialect="duckdb", where="item_no > 99")
    assert r["status"] == "error" and "matched no rows" in r["error"]


def test_profile_compares_only_rows_both_sides_have(con):
    # CI holds 2 of prod's 10 rows (a partial build): sums must cover those 2 rows on both sides.
    con.execute("create table prod.part as select i as id, i * 10.0 as amt from range(10) r(i)")
    con.execute("create table ci.part as select i as id, i * 10.0 + 1 as amt from range(2) r(i)")
    r = D.diff_model(runner(con), model="part", prod=("prod", "part"), ci=("ci", "part"), primary_key="id", dialect="duckdb")
    prof = {c["name"]: c for c in r["columns"]}["amt"]["profile"]
    assert (prof["prod"]["n"], prof["prod"]["sm"], prof["ci"]["sm"]) == (2, 10.0, 12.0)


def test_added_column_lists_its_values_in_the_build(con):
    con.execute("create table prod.nc as select i as id from range(5) r(i)")
    con.execute("create table ci.nc as select i as id, case when i < 3 then 2 else 3 end as doc_type from range(5) r(i)")
    r = D.diff_model(runner(con), model="nc", prod=("prod", "nc"), ci=("ci", "nc"), primary_key="id", dialect="duckdb")
    col = {c["name"]: c for c in r["columns"]}["doc_type"]
    assert col["status"] == "added"
    assert col["values"] == [{"value": "2", "rows": 3}, {"value": "3", "rows": 2}]
    assert col["profile"]["prod"] is None and col["profile"]["ci"]["sm"] == 12.0


def test_new_and_dropped_columns_get_a_sample_of_rows_both_sides_have(con):
    con.execute("create table prod.sc as select i as id, 'x' as old_c from range(3) r(i)")
    con.execute("create table ci.sc as select i as id, i * 2 as new_c from range(4) r(i)")
    r = D.diff_model(runner(con), model="sc", prod=("prod", "sc"), ci=("ci", "sc"), primary_key="id", dialect="duckdb")
    assert r["schema_rows"] == [{"key": str(i), "added": {"new_c": i * 2}, "removed": {"old_c": "x"}} for i in range(3)]


def test_dbt_event_time_filter_is_not_a_star_read():
    # dbt --sample wraps the ref; the child still names its own columns.
    compiled = ("select document_no, sum(amt) from (select * from \"ci\".\"marts\".\"fct_sales_txn_line\" "
                "where posting_date >= '2026-11-01 00:00:00+00:00' and posting_date < '2026-12-10 00:00:00+00:00') "
                "_dbt_et_filter_subq_fct_sales_txn_line group by 1")
    assert not D._star_from(compiled, "fct_sales_txn_line")
    duck = "select a from (select * from ci.marts.fct_sales_txn_line where posting_date >= '2026-11-01') t"
    assert not D._star_from(duck, "fct_sales_txn_line")
    reads = D.column_reads({}, {"agg": [compiled]})("agg", "fct_sales_txn_line")
    assert reads is not None and "xprt_document_type" not in reads
    # A real star read is still caught.
    assert D._star_from("select * from (select * from x.fct_sales_txn_line where d >= '2026-01-01') s, x.fct_sales_txn_line", "fct_sales_txn_line")
