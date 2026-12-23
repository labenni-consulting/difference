"""Row-level data diff (prod vs CI rebuild) for every model the PR can reach.

This module answers the reviewer's question: **which rows and columns
change, in the changed model and in every downstream model?**

The walk goes through the impact graph in topological order. A downstream model
is only diffed when something above it actually changed; a model whose parents
are all identical is recorded as skipped. That keeps the cost proportional to
the real blast radius and gives each diffed model an origin:

* ``own``       – directly modified in this PR
* ``inherited`` – not edited, but a parent's data changed
* ``new``       – no prod relation to compare with

The SQL is plain ANSI (full outer join, ``is distinct from``) so the same code
runs on PostgreSQL in CI and on DuckDB in the unit tests / demo. Only the key
hash used for sampling differs per dialect.
"""
from __future__ import annotations

import functools
import re
import sys
import time
from collections import deque
from collections.abc import Callable
from typing import Any

Run = Callable[[str], list[dict[str, Any]]]

# Why a downstream model was skipped; triage reads these to tell "unchanged" from "not compared".
SKIP_NO_PARENT_CHANGED = "no parent changed"
SKIP_PARENT_ONLY_ADDED_COLUMNS = "parent only added columns this model does not read"

DEFAULT_ROW_LIMIT = 100  # sample rows per kind (changed / added / removed)
MAX_TRANSITION_COLUMNS = 8
TRANSITIONS_PER_COLUMN = 5
DEFAULT_MAX_ROWS = 5_000_000  # above this both sides are key-hash sampled
DEFAULT_SAMPLE_MOD = 20  # keep 1 in N keys when sampling
MAX_SAME_COLUMNS = 80  # unchanged columns kept per changed sample row (for "show all columns" and search)
SCHEMA_ROW_LIMIT = 20  # rows in both sides shown with the values of a new or dropped column
MAX_CELL_COLUMNS = 12 # columns shown per added / removed sample row
# Repo-wide sentinels (AGENTS.md § Sentinels): a value that *becomes* one of these (or NULL)
# is a sharper review signal than "value changed".
SENTINELS = ("UNKNOWN", "NONE", "N/A", "INVALID")


def q(ident: str) -> str:
    return '"' + str(ident).replace('"', '""') + '"'


def progress(kind: str, name: str, started: float, status: Any) -> None:
    """One line per model or test on stderr, flushed at once: name, seconds, status."""
    print(f"[{kind}] {name}: {time.monotonic() - started:.1f}s {status}", file=sys.stderr, flush=True)


def lit(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def rel(schema_table: tuple[str, ...]) -> str:
    return ".".join(q(part) for part in schema_table)


def split_key(primary_key: str | None) -> list[str]:
    return [k.strip() for k in (primary_key or "").split(",") if k.strip()]


def topo_order(models: set[str], edges: list[dict[str, str]]) -> list[str]:
    """Kahn topological order of ``models`` (parents before children)."""
    parents: dict[str, set[str]] = {m: set() for m in models}
    children: dict[str, set[str]] = {m: set() for m in models}
    for e in edges:
        a, b = e.get("from"), e.get("to")
        if a in models and b in models and a != b:
            parents[b].add(a)
            children[a].add(b)
    ready = deque(sorted(m for m, p in parents.items() if not p))
    out: list[str] = []
    while ready:
        m = ready.popleft()
        out.append(m)
        for c in sorted(children[m]):
            parents[c].discard(m)
            if not parents[c]:
                ready.append(c)
    out.extend(sorted(models - set(out)))  # cycle guard: never drop a model
    return out


def _columns(run: Run, schema_table: tuple[str, ...]) -> dict[str, str]:
    if len(schema_table) == 3:
        catalog, schema, table = schema_table
        cat_filter = f"and table_catalog = {lit(catalog)} "
    else:
        schema, table = schema_table
        cat_filter = ""
    rows = run(
        "select column_name, data_type from information_schema.columns "
        f"where table_schema = {lit(schema)} "
        f"{cat_filter}"
        f"and table_name = {lit(table)} order by ordinal_position"
    )
    return {r["column_name"]: str(r["data_type"]) for r in rows}


def _from(schema_table: tuple[str, ...], where: str | None = None) -> str:
    """The relation, or only its rows matching ``where`` (a filter on its own columns, unqualified)."""
    return f"(select * from {rel(schema_table)} w where ({where}))" if where else rel(schema_table)


def _count(run: Run, schema_table: tuple[str, ...], where: str | None = None) -> int:
    return _count_src(run, _from(schema_table, where))


def _count_src(run: Run, src: str) -> int:
    return int(run(f"select count(*) as n from {src} n")[0]["n"])


def _by_key(side: tuple[str, ...], other: tuple[str, ...], keys: list[str], where: str) -> str:
    """Rows of ``side`` whose key matches ``where`` on either side: the row itself, or the same key on ``other``.

    So a row whose filtered column changes stays one changed row instead of a removed plus an added one.
    Two disjoint branches (not one ``or``) so Postgres plans the second as a semi-join whatever ``work_mem`` is;
    ``is not true`` also covers a NULL filter value, so no row lands in both branches."""
    wk = ", ".join(f"w.{q(k)}" for k in keys)
    ok = ", ".join(f"o.{q(k)}" for k in keys)
    return (f"(select * from {rel(side)} w where ({where}) "
            f"union all select * from {rel(side)} w where ({where}) is not true "
            f"and ({wk}) in (select {ok} from {rel(other)} o where ({where})))")


def _key_hash(keys: list[str], alias: str, dialect: str) -> str:
    expr = " || '|' || ".join(f"cast({alias}.{q(k)} as text)" for k in keys)
    return f"abs(hashtext({expr}))" if dialect == "postgres" else f"hash({expr})"


def _source(base: str, keys: list[str], sample_mod: int | None, dialect: str) -> str:
    if not sample_mod:
        return base
    return (
        f"(select * from {base} t "
        f"where {_key_hash(keys, 't', dialect)} % {int(sample_mod)} = 0)"
    )


_FRACTIONAL = ("numeric", "decimal", "double", "real", "float")
_NUM_TYPE = {"postgres": "numeric", "duckdb": "double"}


def _is_fractional(data_type: str) -> bool:
    return str(data_type).lower().startswith(_FRACTIONAL)


class Cmp(dict):
    """Shared columns → "same type?" plus how a value difference is decided.

    Fractional numbers can be rounded to ``dec`` decimals on both sides so float noise
    (``0.1 + 0.2`` vs ``0.3``) is not a change. A column whose type differs between the
    sides is compared as text.
    """

    def __init__(self, same_type: dict[str, bool], numeric: set[str], dec: int | None, dialect: str):
        super().__init__(same_type)
        self.numeric, self.dec, self.numtype = numeric, dec, _NUM_TYPE.get(dialect, "numeric")

    def differs(self, col: str) -> str:
        p, c = f"p.{q(col)}", f"c.{q(col)}"
        if self.dec is not None and col in self.numeric:
            n = self.numtype
            return f"round(cast({p} as {n}), {int(self.dec)}) is distinct from round(cast({c} as {n}), {int(self.dec)})"
        if self[col]:
            return f"{p} is distinct from {c}"
        return f"cast({p} as text) is distinct from cast({c} as text)"


def _empty(alias: str, col: str) -> str:
    vals = ", ".join(lit(v) for v in SENTINELS)
    return f"({alias}.{q(col)} is null or cast({alias}.{q(col)} as text) in ({vals}))"


def _join(keys: list[str]) -> str:
    return " and ".join(f"p.{q(k)} = c.{q(k)}" for k in keys)


def build_summary_sql(
    prod_src: str, ci_src: str, keys: list[str], shared: Cmp
) -> str:
    k0 = keys[0]
    cols = [c for c in shared if c not in keys]
    both = f"p.{q(k0)} is not null and c.{q(k0)} is not null"
    diffs = ",\n  ".join(
        f"count(*) filter (where {both} and {shared.differs(c)}) as {q('d_' + str(i))},\n  "
        f"count(*) filter (where {both} and {_empty('c', c)} and not {_empty('p', c)}) as {q('e_' + str(i))}"
        for i, c in enumerate(cols)
    )
    sep = ",\n  " if diffs else ""
    return (
        "select\n"
        f"  count(*) filter (where p.{q(k0)} is not null and c.{q(k0)} is not null) as n_both,\n"
        f"  count(*) filter (where c.{q(k0)} is null) as n_removed,\n"
        f"  count(*) filter (where p.{q(k0)} is null) as n_added"
        f"{sep}{diffs}\n"
        f"from {prod_src} p full outer join {ci_src} c on {_join(keys)}"
    )


def build_sample_sql(
    prod_src: str,
    ci_src: str,
    keys: list[str],
    shared: Cmp,
    kind: str,
    limit: int,
) -> str:
    k0 = keys[0]
    cols = [c for c in shared if c not in keys]
    key_expr = ", ".join(f"coalesce(p.{q(k)}, c.{q(k)}) as {q('k_' + str(i))}" for i, k in enumerate(keys))
    pair = ",\n  ".join(
        f"p.{q(c)} as {q('p_' + str(i))}, c.{q(c)} as {q('c_' + str(i))}"
        for i, c in enumerate(cols)
    )
    if kind == "added":
        where = f"p.{q(k0)} is null"
    elif kind == "removed":
        where = f"c.{q(k0)} is null"
    else:
        any_diff = " or ".join(shared.differs(c) for c in cols) or "false"
        where = f"p.{q(k0)} is not null and c.{q(k0)} is not null and ({any_diff})"
    order = ", ".join(str(i + 1) for i in range(len(keys)))
    cols_sql = f",\n  {pair}" if pair else ""
    return (
        f"select {key_expr}{cols_sql}\n"
        f"from {prod_src} p full outer join {ci_src} c on {_join(keys)}\n"
        f"where {where}\norder by {order} limit {int(limit)}"
    )


def _row_hash(cols: list[str], alias: str, dialect: str) -> str:
    return _row_hash_exprs([f"{alias}.{q(c)}" for c in cols], dialect)


def _row_hash_exprs(exprs: list[str], dialect: str) -> str:
    """Hash of one row built from SQL expressions; NULL hashes as a fixed marker."""
    # Length prefix per value keeps the encoding unambiguous: ('a|b','c') != ('a','b|c'), and a
    # NULL (no prefix, just the marker) never equals the text of the marker.
    parts = ", ".join(
        f"coalesce(cast(length(cast({e} as text)) as text) || ':' || cast({e} as text), '\u2205')"
        for e in exprs
    )
    if dialect == "postgres":
        # VARIADIC ARRAY avoids PostgreSQL's 100-argument FUNC_MAX_ARGS limit on wide models.
        row = f"concat_ws('|', VARIADIC array[{parts}])"
        return f"cast(('x' || substr(md5({row}), 1, 15))::bit(60)::bigint as numeric)"
    row = f"concat_ws('|', {parts})"
    return f"cast(hash({row}) as hugeint)"


def _row_exprs(shared: Cmp, alias: str) -> list[str]:
    """Each shared column normalised the way ``Cmp.differs`` compares it (fractional → rounded)."""
    out = []
    for c in shared:
        col = f"{alias}.{q(c)}"
        if shared.dec is not None and c in shared.numeric:
            col = f"round(cast({col} as {shared.numtype}), {int(shared.dec)})"
        out.append(col)
    return out


def build_row_multiset_sql(
    prod_rel: str, ci_rel: str, shared: Cmp, dialect: str, sample_mod: int | None = None,
) -> str:
    """Compare two tables as multisets of whole rows (for models without a key).

    Rows are counted per row hash on each side; a hash held n times in prod and m times in CI
    gives min(n, m) same rows and the rest prod-only or CI-only. With ``sample_mod`` only
    hashes divisible by it are kept, so identical rows are sampled identically on both sides.
    """
    def side(src: str) -> str:
        h = _row_hash_exprs(_row_exprs(shared, "t"), dialect)
        where = f" where s.h % {int(sample_mod)} = 0" if sample_mod else ""
        return f"(select s.h, count(*) as n from (select {h} as h from {src} t) s{where} group by s.h)"

    pn, cn = "coalesce(p.n, 0)", "coalesce(c.n, 0)"
    return (
        f"select sum(least({pn}, {cn})) as same,\n"
        f"  sum(greatest({cn} - {pn}, 0)) as ci_only,\n"
        f"  sum(greatest({pn} - {cn}, 0)) as prod_only\n"
        f"from {side(prod_rel)} p full outer join {side(ci_rel)} c on p.h = c.h"
    )


def _fingerprint(run: Run, src: str, cols: list[str], dialect: str) -> tuple[int, int]:
    """Row count + order-independent hash sum: one cheap scan, no join."""
    sql = f"select count(*) as n, coalesce(sum({_row_hash(cols, 't', dialect)}), 0) as h from {src} t"
    r = run(sql)[0]
    return int(r["n"]), int(r["h"])


def _dup_keys(run: Run, src: str, keys: list[str]) -> int:
    cols = ", ".join(f"t.{q(k)}" for k in keys)
    return int(run(f"select count(*) as n from (select 1 from {src} t group by {cols} having count(*) > 1) d")[0]["n"])


def _dup_keys_grown(run: Run, prod_src: str, ci_src: str, keys: list[str]) -> int | None:
    """Repeated keys that have more rows in the CI build than in prod; ``None`` when unknown.

    The number of repeated keys alone hides a key that repeats more often, or another key that repeats.
    """
    cols = ", ".join(f"t.{q(k)} as k{i}" for i, k in enumerate(keys))
    names = ", ".join(f"k{i}" for i in range(len(keys)))
    sql = (
        f"select count(*) as n from (select 1 from (select {cols}, 1 as p, 0 as c from {prod_src} t "
        f"union all select {cols}, 0 as p, 1 as c from {ci_src} t) u "
        f"group by {names} having sum(c) > 1 and sum(c) > sum(p)) d"
    )
    try:
        return int(run(sql)[0]["n"])
    except Exception:  # noqa: BLE001 — e.g. a key whose type changed; must not hide the diff itself
        return None


def _without_dup_keys(src: str, keys: list[str], both_sides: list[str]) -> str:
    """``src`` minus every key that occurs more than once on either side.

    A non-unique key fans the join out (n×m rows), so identical tables would report
    changes. Like dbt's Compare panel, only keys that are unique on both sides are compared.
    """
    conds = []
    for other in both_sides:
        cols = ", ".join(f"x.{q(k)}" for k in keys)
        on = " and ".join(f"d.{q(k)} = t.{q(k)}" for k in keys)
        conds.append(
            f"not exists (select 1 from (select {cols} from {other} x group by {cols} "
            f"having count(*) > 1) d where {on})"
        )
    return f"(select * from {src} t where {' and '.join(conds)})"


def _jsonable(v: Any) -> Any:
    if v is None or isinstance(v, (bool, int, float, str)):
        return v
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return str(v)


def _diff_model(
    run: Run,
    *,
    model: str,
    prod: tuple[str, str] | None,
    ci: tuple[str, str],
    primary_key: str | None,
    dialect: str = "postgres",
    row_limit: int = DEFAULT_ROW_LIMIT,
    max_rows: int = DEFAULT_MAX_ROWS,
    sample_mod: int = DEFAULT_SAMPLE_MOD,
    round_decimals: int | None = None,
    key_source: str | None = None,
    exclude_columns: dict[str, str] | None = None,
    ci_partial: bool = False,
    where: str | None = None,
) -> dict[str, Any]:
    """Diff one model. Never raises: failures come back as ``status: error``.

    ``where``: compare only the rows matching this filter (e.g. one invoice:
    ``document_no = 'WF123'``). It is plain SQL on the model's own columns, unqualified; the
    caller owns it (never user input). With a key, a row is selected when it matches on prod or
    on CI, and both sides are cut to those keys, so a row whose filtered column changes counts as
    changed; without a key each side is filtered on its own. Row counts and sampling follow the
    selection; ``built`` (the build time) still describes the whole table, not the selection.

    ``ci_partial``: the CI build holds only part of the data (e.g. ``dbt --sample``), so a
    key that exists only in prod was most likely not built, not removed. Those keys are
    counted in ``rows_prod_only`` instead of ``rows_removed`` and do not make the model
    "changed": only the rows both sides hold are compared.
    """
    out: dict[str, Any] = {
        "model": model,
        "key": primary_key,
        "key_source": key_source,
        "round_decimals": round_decimals,
        "status": "identical",
        "rows_prod": None,
        "rows_ci": None,
        "rows_same": 0,
        "rows_changed": 0,
        "rows_added": 0,
        "rows_removed": 0,
        "rows_prod_only": 0,
        "columns": [],
        "rows": [],
        "sampled": None,
        "dup_keys": None,
        "identical_by_hash": False,
        "built": None,
        "error": None,
        "where": where,
    }
    try:
        ci_cols = _columns(run, ci)
        out["rows_ci"] = _count(run, ci, where)
        if prod is None:
            out["status"] = "new"
            out["rows_added"] = out["rows_ci"]
            out["columns"] = [
                {"name": c, "status": "added", "changed_rows": None, "pct_same": None,
                 "type_prod": None, "type_ci": t}
                for c, t in ci_cols.items()
            ]
            if row_limit > 0:
                out["rows"] = _new_samples(run, _from(ci, where), split_key(primary_key), list(ci_cols), row_limit)
            return out
        prod_cols = _columns(run, prod)
        out["rows_prod"] = _count(run, prod, where)
        ignored = {c: why for c, why in (exclude_columns or {}).items() if c in ci_cols and c in prod_cols}
        shared = Cmp(
            {c: prod_cols[c] == ci_cols[c] for c in ci_cols if c in prod_cols and c not in ignored},
            {c for c in ci_cols if c in prod_cols and c not in ignored
             and _is_fractional(ci_cols[c]) and _is_fractional(prod_cols[c])},
            round_decimals,
            dialect,
        )
        added_cols = [c for c in ci_cols if c not in prod_cols]
        removed_cols = [c for c in prod_cols if c not in ci_cols]

        keys = split_key(primary_key)
        if not keys or any(k not in shared for k in keys):
            out["columns"] = _schema_only_columns(ci_cols, prod_cols, ignored, round_decimals)
            if keys:
                out["declared_key"] = primary_key
            if not shared:
                return _counts_only(out, ci_partial)
            return _diff_by_row(run, out, prod, ci, shared, ignored, dialect, max_rows, sample_mod, ci_partial, where)

        prod_base, ci_base = rel(prod), rel(ci)
        if where:
            prod_base, ci_base = _by_key(prod, ci, keys, where), _by_key(ci, prod, keys, where)
            out["rows_prod"], out["rows_ci"] = _count_src(run, prod_base), _count_src(run, ci_base)
        mod = sample_mod if max(out["rows_prod"], out["rows_ci"]) > max_rows else None
        if mod:
            out["sampled"] = {"keep_one_in": mod}
        prod_src = _source(prod_base, keys, mod, dialect)
        ci_src = _source(ci_base, keys, mod, dialect)

        if not added_cols and not removed_cols and all(shared.values()) and len(shared) + len(ignored) == len(ci_cols):
            # Cheap check first: identical schema and an equal row-hash sum → identical, skip the join.
            all_cols = list(shared)
            fp, fc = _fingerprint(run, prod_src, all_cols, dialect), _fingerprint(run, ci_src, all_cols, dialect)
            if fp == fc:
                out["identical_by_hash"] = True
                out["rows_same"] = fp[0]
                out["columns"] = [
                    {"name": c, "status": "ignored", "reason": ignored[c], "changed_rows": None, "pct_same": None,
                     "type_prod": prod_cols[c], "type_ci": ci_cols[c]} if c in ignored else
                    {"name": c, "status": "key" if c in keys else "same", "changed_rows": 0, "pct_same": 100.0,
                     "to_empty": 0, "type_prod": prod_cols[c], "type_ci": ci_cols[c]}
                    for c in ci_cols
                ]
                return out
        dp, dc = _dup_keys(run, prod_src, keys), _dup_keys(run, ci_src, keys)
        if dp or dc:
            out["dup_keys"] = {"prod": dp, "ci": dc}
            if ci_partial:
                out["dup_keys_grown"] = _dup_keys_grown(run, prod_src, ci_src, keys)
            prod_src, ci_src = (
                _without_dup_keys(prod_src, keys, [prod_src, ci_src]),
                _without_dup_keys(ci_src, keys, [prod_src, ci_src]),
            )

        cols = [c for c in shared if c not in keys]
        summ = run(build_summary_sql(prod_src, ci_src, keys, shared))[0]
        out["rows_added"] = int(summ["n_added"])
        out["rows_removed"] = int(summ["n_removed"])
        if ci_partial:
            out["rows_prod_only"], out["rows_removed"] = out["rows_removed"], 0
        n_both = int(summ["n_both"])
        changed_per_col = {c: int(summ[f"d_{i}"]) for i, c in enumerate(cols)}
        to_empty = {c: int(summ[f"e_{i}"]) for i, c in enumerate(cols)}

        col_rows: list[dict[str, Any]] = []
        for c in ci_cols:
            if c in ignored:
                col_rows.append({"name": c, "status": "ignored", "reason": ignored[c], "changed_rows": None,
                                 "pct_same": None, "type_prod": prod_cols.get(c), "type_ci": ci_cols[c]})
            elif c in keys:
                col_rows.append({"name": c, "status": "key", "changed_rows": 0,
                                 "pct_same": 100.0, "type_prod": prod_cols.get(c),
                                 "type_ci": ci_cols[c]})
            elif c in added_cols:
                col_rows.append({"name": c, "status": "added", "changed_rows": None,
                                 "pct_same": None, "type_prod": None, "type_ci": ci_cols[c]})
            else:
                n = changed_per_col[c]
                row = {
                    "name": c,
                    "status": "changed" if n or _type_changed(shared, c) else "same",
                    "changed_rows": n,
                    "pct_same": round(100.0 * (n_both - n) / n_both, 2) if n_both else None,
                    "to_empty": to_empty[c],
                    "type_prod": prod_cols[c],
                    "type_ci": ci_cols[c],
                }
                if not shared[c]:
                    row["type_changed"] = True
                col_rows.append(row)
        for c in removed_cols:
            col_rows.append({"name": c, "status": "removed", "changed_rows": None,
                             "pct_same": None, "type_prod": prod_cols[c], "type_ci": None})
        out["columns"] = col_rows

        rows_changed = sum(1 for v in changed_per_col.values() if v)  # columns touched
        out["rows_changed"] = _rows_with_any_diff(run, prod_src, ci_src, keys, shared, cols)
        out["rows_same"] = n_both - out["rows_changed"]

        out["rows"] = _samples(run, prod_src, ci_src, keys, shared, cols, row_limit,
                               kinds=("changed", "added") if ci_partial else ("changed", "added", "removed"))
        for cr in [c for c in col_rows if c["status"] == "changed" and c.get("changed_rows")][:MAX_TRANSITION_COLUMNS]:
            cr["transitions"] = _transitions(run, prod_src, ci_src, keys, shared, cr["name"])
            cr["profile"] = _profile_pair(run, prod_src, ci_src, keys, cr["name"], cr["type_prod"], cr["type_ci"])
        if (added_cols or removed_cols) and row_limit > 0:
            out["schema_rows"] = _schema_rows(run, prod_src, ci_src, keys, added_cols, removed_cols,
                                              min(row_limit, SCHEMA_ROW_LIMIT))
        # A new column has nothing to compare against: show what your build put in it.
        for cr in [c for c in col_rows if c["status"] == "added"][:MAX_TRANSITION_COLUMNS]:
            cr["values"] = _top_values(run, ci_src, cr["name"])
            prof = _profile(run, ci_src, cr["name"], cr["type_ci"] or "")
            if prof:
                cr["profile"] = {"prod": None, "ci": prof}
        out["built"] = _built_at(run, prod, ci, ignored)
        schema_changed = bool(added_cols or removed_cols) or any(_type_changed(shared, c) for c in shared)
        if (out["rows_changed"] or out["rows_added"] or out["rows_removed"]
                or rows_changed or schema_changed):
            out["status"] = "changed"
        return out
    except Exception as exc:  # noqa: BLE001 — one bad model must not sink the page
        out["status"] = "error"
        out["error"] = str(exc)
        for side, relation in (("prod", prod), ("ci", ci)):
            if where and relation is not None:
                try:
                    _count(run, relation)
                except Exception:  # noqa: BLE001 — the table itself fails, not the filter: keep the real error
                    break
                try:
                    _count(run, relation, where)
                except Exception as exc_side:  # noqa: BLE001 — name the side the filter fails on
                    out["error"] = (f"where filter fails on {side} (a column it uses may be missing there): "
                                    f"{exc_side}")
                    break
        return out


@functools.wraps(_diff_model)
def diff_model(run: Run, **kwargs: Any) -> dict[str, Any]:
    kwargs["where"] = (kwargs.get("where") or "").strip() or None  # empty or blank = no filter
    out = _diff_model(run, **kwargs)
    if kwargs["where"] and out["status"] != "error" and not out["rows_prod"] and out["rows_ci"] == 0:
        out["status"] = "error"
        out["identical_by_hash"] = False
        out["error"] = "where filter matched no rows on either side; nothing was compared"
    return out


def _counts_only(out: dict[str, Any], ci_partial: bool) -> dict[str, Any]:
    """No key and no shared column to match rows on: compare row counts and the column list only."""
    out["status"] = "no_key"
    out["error"] = ("No usable primary key (set meta.pr_impact_pk) — only row counts and "
                    "the column list are compared.")
    out["rows_added"] = max(0, (out["rows_ci"] or 0) - (out["rows_prod"] or 0))
    out["rows_removed"] = max(0, (out["rows_prod"] or 0) - (out["rows_ci"] or 0))
    if ci_partial:
        out["rows_prod_only"], out["rows_removed"] = out["rows_removed"], 0
    return out


def _diff_by_row(
    run: Run, out: dict[str, Any], prod: tuple[str, str], ci: tuple[str, str], shared: Cmp,
    ignored: dict[str, str], dialect: str, max_rows: int, sample_mod: int, ci_partial: bool,
    where: str | None = None,
) -> dict[str, Any]:
    """No key: match rows on all their shared values. A row with one changed value counts as
    one CI-only row plus one prod-only row."""
    mod = sample_mod if max(out["rows_prod"], out["rows_ci"]) > max_rows else None
    if mod:
        out["sampled"] = {"keep_one_in": mod}
    r = run(build_row_multiset_sql(_from(prod, where), _from(ci, where), shared, dialect, mod))[0]
    out["matched_by"], out["key"], out["error"] = "row", None, None
    same, ci_only, prod_only = (int(r[k] or 0) for k in ("same", "ci_only", "prod_only"))
    out["rows_same"], out["rows_added"], out["rows_changed"] = same, ci_only, 0
    if ci_partial:
        out["rows_prod_only"], out["rows_removed"] = prod_only, 0
    else:
        out["rows_removed"] = prod_only
    out["built"] = _built_at(run, prod, ci, ignored)
    schema_changed = any(c["status"] in ("added", "removed", "changed") for c in out["columns"])
    if ci_only or schema_changed or (prod_only and not ci_partial):
        out["status"] = "changed"
    return out


def _type_changed(shared: Cmp, col: str) -> bool:
    """A real type change. Two fractional types (``double`` vs ``decimal(18,2)``) are compared
    on their rounded values, so a different spelling of "a number with decimals" is no change
    of its own: when the values match, the column is the same. Without rounding the values are
    compared as text, so the type change counts."""
    return not shared[col] and not (col in shared.numeric and shared.dec is not None)


def _schema_only_columns(
    ci_cols: dict[str, str], prod_cols: dict[str, str], ignored: dict[str, str] | None = None,
    round_decimals: int | None = None,
) -> list[dict[str, Any]]:
    ign = ignored or {}
    res: list[dict[str, Any]] = []
    for c, t in ci_cols.items():
        if c in ign:
            res.append({"name": c, "status": "ignored", "reason": ign[c], "changed_rows": None,
                        "pct_same": None, "type_prod": prod_cols.get(c), "type_ci": t})
            continue
        if c not in prod_cols:
            st = "added"
        elif prod_cols[c] == t or (
            round_decimals is not None and _is_fractional(prod_cols[c]) and _is_fractional(t)
        ):
            st = "same"
        else:
            st = "changed"
        row = {"name": c, "status": st, "changed_rows": None, "pct_same": None,
               "type_prod": prod_cols.get(c), "type_ci": t}
        if st == "same" and prod_cols.get(c) != t and c in prod_cols:
            row["type_changed"] = True  # shown only: no values are compared here
        res.append(row)
    for c, t in prod_cols.items():
        if c not in ci_cols:
            res.append({"name": c, "status": "removed", "changed_rows": None,
                        "pct_same": None, "type_prod": t, "type_ci": None})
    return res


def _rows_with_any_diff(
    run: Run, prod_src: str, ci_src: str, keys: list[str],
    shared: Cmp, cols: list[str],
) -> int:
    if not cols:
        return 0
    any_diff = " or ".join(shared.differs(c) for c in cols)
    k0 = keys[0]
    sql = (
        f"select count(*) as n from {prod_src} p join {ci_src} c on {_join(keys)} "
        f"where p.{q(k0)} is not null and ({any_diff})"
    )
    return int(run(sql)[0]["n"])


def _transitions(
    run: Run, prod_src: str, ci_src: str, keys: list[str], shared: Cmp, col: str,
) -> list[dict[str, Any]]:
    """Most common old → new value pairs of one changed column (e.g. false → true: 10,631)."""
    sql = (
        f"select cast(p.{q(col)} as text) as old_v, cast(c.{q(col)} as text) as new_v, count(*) as n "
        f"from {prod_src} p join {ci_src} c on {_join(keys)} "
        f"where p.{q(keys[0])} is not null and ({shared.differs(col)}) "
        f"group by 1, 2 order by 3 desc limit {TRANSITIONS_PER_COLUMN}"
    )
    try:
        return [{"old": r["old_v"], "new": r["new_v"], "rows": int(r["n"])} for r in run(sql)]
    except Exception:  # noqa: BLE001 — a missing breakdown must not hide the diff itself
        return []


_NUMERIC_TYPES = ("int", "bigint", "smallint", "numeric", "decimal", "double", "real", "float", "tinyint", "hugeint")


def _profile_exprs(c: str, data_type: str) -> tuple[str, dict[str, str]]:
    """Profile kind and the aggregate expressions over the quoted column ``c`` for one side."""
    t = str(data_type).lower()
    if t.startswith("bool"):
        return "bool", {"n": "count(*)", "v": f"sum(case when {c} then 1 else 0 end)",
                        "nul": f"sum(case when {c} is null then 1 else 0 end)"}
    if t.startswith(_NUMERIC_TYPES):
        return "number", {"n": "count(*)", "nn": f"count({c})", "sm": f"sum({c})", "av": f"avg({c})",
                          "mn": f"min({c})", "mx": f"max({c})"}
    return "text", {"n": "count(*)", "dv": f"count(distinct {c})", "nul": f"sum(case when {c} is null then 1 else 0 end)"}


def _profile_row(kind: str, r: dict[str, Any], pre: str = "") -> dict[str, Any]:
    g = lambda k: r[pre + k]  # noqa: E731
    if kind == "bool":
        return {"kind": "bool", "n": int(g("n")), "true": int(g("v") or 0), "nulls": int(g("nul") or 0)}
    if kind == "number":
        return {"kind": "number", "n": int(g("n")), "nulls": int(g("n")) - int(g("nn")),
                **{k: (None if g(k) is None else float(g(k))) for k in ("sm", "av", "mn", "mx")}}
    return {"kind": "text", "n": int(g("n")), "distinct": int(g("dv")), "nulls": int(g("nul") or 0)}


def _profile(run: Run, src: str, col: str, data_type: str) -> dict[str, Any] | None:
    """What the column looks like on one side: share true (bool), sum/avg/min/max (number), distinct (other)."""
    kind, exprs = _profile_exprs(q(col), data_type)
    try:
        return _profile_row(kind, run(f"select {', '.join(f'{e} as {k}' for k, e in exprs.items())} from {src} s")[0])
    except Exception:  # noqa: BLE001 — a missing profile must not hide the diff itself
        return None


def _profile_pair(
    run: Run, prod_src: str, ci_src: str, keys: list[str], col: str, type_prod: str | None, type_ci: str | None,
) -> dict[str, Any] | None:
    """Profile both sides over the rows they share by key, so a CI build that holds part of the data compares like with like.

    One scan of the join serves both sides.
    """
    kp, ep = _profile_exprs(f"p.{q(col)}", type_prod or "")
    kc, ec = _profile_exprs(f"c.{q(col)}", type_ci or "")
    if kp != kc:
        return None
    sel = ", ".join([f"{e} as p_{k}" for k, e in ep.items()] + [f"{e} as c_{k}" for k, e in ec.items()])
    try:
        r = run(f"select {sel} from {prod_src} p join {ci_src} c on {_join(keys)} where p.{q(keys[0])} is not null")[0]
        return {"prod": _profile_row(kp, r, "p_"), "ci": _profile_row(kc, r, "c_"), "basis": "matched"}
    except Exception:  # noqa: BLE001 — a missing profile must not hide the diff itself
        return None


def _top_values(run: Run, src: str, col: str) -> list[dict[str, Any]]:
    """Most common values of one column on one side (a new column's contents)."""
    sql = (f"select cast({q(col)} as text) as v, count(*) as n from {src} s "
           f"group by 1 order by 2 desc, 1 limit {TRANSITIONS_PER_COLUMN}")
    try:
        return [{"value": r["v"], "rows": int(r["n"])} for r in run(sql)]
    except Exception:  # noqa: BLE001 — a missing breakdown must not hide the diff itself
        return []


def _built_at(run: Run, prod: tuple[str, str], ci: tuple[str, str], ignored: dict[str, str]) -> dict[str, Any] | None:
    """When each side was built, read from the model's own build-time column (``current_timestamp`` as ...)."""
    for col, why in ignored.items():
        if not why.startswith("build time"):
            continue
        try:
            return {"column": col,
                    "prod": _jsonable(run(f"select max({q(col)}) as t from {rel(prod)}")[0]["t"]),
                    "ci": _jsonable(run(f"select max({q(col)}) as t from {rel(ci)}")[0]["t"])}
        except Exception:  # noqa: BLE001
            return None
    return None


def _new_samples(
    run: Run, ci_src: str, keys: list[str], cols: list[str], limit: int,
) -> list[dict[str, Any]]:
    has_keys = bool(keys) and all(k in cols for k in keys)
    if has_keys:
        non_key = [c for c in cols if c not in keys][:MAX_CELL_COLUMNS]
        sel = ", ".join(
            [f"{q(k)} as k_{i}" for i, k in enumerate(keys)]
            + [f"{q(c)} as c_{i}" for i, c in enumerate(non_key)]
        )
        order = ", ".join(q(k) for k in keys)
        sql = f"select {sel} from {ci_src} s order by {order} limit {int(limit)}"
    else:
        non_key = cols[:MAX_CELL_COLUMNS]
        sel = ", ".join(f"{q(c)} as c_{i}" for i, c in enumerate(non_key))
        sql = f"select {sel} from {ci_src} s limit {int(limit)}"
    out: list[dict[str, Any]] = []
    for idx, rec in enumerate(run(sql)):
        key = (
            " · ".join(str(_jsonable(rec[f"k_{i}"])) for i in range(len(keys)))
            if has_keys
            else str(idx + 1)
        )
        cells = {c: {"old": None, "new": _jsonable(rec.get(f"c_{i}"))} for i, c in enumerate(non_key)}
        out.append({"key": key, "kind": "added", "cells": cells})
    return out


def _samples(
    run: Run, prod_src: str, ci_src: str, keys: list[str],
    shared: Cmp, cols: list[str], limit: int,
    kinds: tuple[str, ...] = ("changed", "added", "removed"),
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for kind in kinds:
        for rec in run(build_sample_sql(prod_src, ci_src, keys, shared, kind, limit)):
            key = " · ".join(str(_jsonable(rec[f"k_{i}"])) for i in range(len(keys)))
            cells: dict[str, dict[str, Any]] = {}
            same: dict[str, Any] = {}
            for i, c in enumerate(cols):
                old, new = _jsonable(rec.get(f"p_{i}")), _jsonable(rec.get(f"c_{i}"))
                if kind == "changed":
                    if old != new:
                        cells[c] = {"old": old, "new": new}
                    elif len(same) < MAX_SAME_COLUMNS:
                        same[c] = new
                elif len(cells) < MAX_CELL_COLUMNS:
                    cells[c] = {"old": old, "new": new}
            row: dict[str, Any] = {"key": key, "kind": kind, "cells": cells}
            if same:
                row["same"] = same
            out.append(row)
    return out


def _schema_rows(
    run: Run, prod_src: str, ci_src: str, keys: list[str],
    added: list[str], removed: list[str], limit: int,
) -> list[dict[str, Any]]:
    """Rows both sides have, with what a new column holds in your build and a dropped one held in prod.

    No row "differs" on such a column (the other side has no value), so the changed-row
    samples never show it; this sample does.
    """
    added, removed = added[:MAX_CELL_COLUMNS], removed[:MAX_CELL_COLUMNS]
    sel = [f"p.{q(k)} as {q('k_' + str(i))}" for i, k in enumerate(keys)]
    sel += [f"c.{q(c)} as {q('a_' + str(i))}" for i, c in enumerate(added)]
    sel += [f"p.{q(c)} as {q('r_' + str(i))}" for i, c in enumerate(removed)]
    order = ", ".join(str(i + 1) for i in range(len(keys)))
    sql = (f"select {', '.join(sel)} from {prod_src} p join {ci_src} c on {_join(keys)} "
           f"where p.{q(keys[0])} is not null order by {order} limit {int(limit)}")
    try:
        recs = run(sql)
    except Exception:  # noqa: BLE001 — a missing sample must not hide the diff itself
        return []
    return [{
        "key": " · ".join(str(_jsonable(r[f"k_{i}"])) for i in range(len(keys))),
        "added": {c: _jsonable(r[f"a_{i}"]) for i, c in enumerate(added)},
        "removed": {c: _jsonable(r[f"r_{i}"]) for i, c in enumerate(removed)},
    } for r in recs]


def walk(
    models: set[str],
    edges: list[dict[str, str]],
    modified: set[str],
    diff_one: Callable[[str], dict[str, Any]],
    reads: Callable[[str, str], set[str] | None] | None = None,
) -> dict[str, Any]:
    """Diff models in topological order, skipping branches whose parents are identical.

    ``reads(child, parent)`` gives the parent columns the child reads (``None`` = unknown).
    A parent whose only change is new columns the child does not read leaves the child's
    data as it was, so the child is skipped too.
    """
    parents: dict[str, list[str]] = {m: [] for m in models}
    for e in edges:
        if e.get("to") in models and e.get("from") in models:
            parents[e["to"]].append(e["from"])
    results: dict[str, dict[str, Any]] = {}
    skipped: list[dict[str, Any]] = []
    changed_status = {"changed", "new", "error", "no_key"}
    for m in topo_order(models, edges):
        ps = sorted(set(parents[m]))
        changed_parents = [
            p for p in ps
            if (results.get(p, {}).get("status") in changed_status or results.get(p, {}).get("dup_keys")
                or _sampled_row_match(results.get(p, {})))
            and not _only_unread_new_columns(results[p], reads(m, p) if reads else None)
        ]
        if m not in modified and not changed_parents:
            unread = [p for p in ps if results.get(p, {}).get("status") == "changed"]
            reason = (SKIP_PARENT_ONLY_ADDED_COLUMNS if unread
                      else SKIP_NO_PARENT_CHANGED if ps else "not modified")
            entry = {"model": m, "parents": ps, "reason": reason}
            prod_only = [p for p in ps if p in modified and results.get(p, {}).get("rows_prod_only", 0) > 0]
            if prod_only:
                entry["parent_prod_only"] = prod_only
            skipped.append(entry)
            continue
        res = diff_one(m)
        res["role"] = "modified" if m in modified else "downstream"
        res["parents"] = ps
        res["inherited_from"] = changed_parents
        if res["status"] == "new":
            res["origin"] = "new"
        elif m in modified:
            res["origin"] = "own"
        else:
            res["origin"] = "inherited"
        results[m] = res
    ordered = [results[m] for m in topo_order(models, edges) if m in results]
    return {"models": ordered, "skipped": skipped}


def _sampled_row_match(res: dict[str, Any]) -> bool:
    """Key-less parent compared on a hash sample: an unsampled change would read as identical."""
    return res.get("matched_by") == "row" and bool(res.get("sampled"))


def _only_unread_new_columns(parent: dict[str, Any], read: set[str] | None) -> bool:
    """True when the parent's only change is added columns, and the child reads none of them."""
    if read is None or parent.get("status") != "changed" or parent.get("dup_keys"):
        return False
    if parent.get("rows_changed") or parent.get("rows_added") or parent.get("rows_removed"):
        return False
    moved = [c for c in parent.get("columns", []) if c["status"] in ("changed", "added", "removed")]
    return bool(moved) and all(c["status"] == "added" and c["name"].lower() not in read for c in moved)


_PARENT = "__parent__"
_NOT_ALIAS = {"join", "inner", "left", "right", "full", "cross", "natural", "outer", "on", "using", "lateral",
              "tablesample", "pivot", "unpivot", "asof", "semi", "anti"}
_FROM_END = {"where", "group", "having", "order", "limit", "qualify", "window", "union", "intersect", "except"}
_STRIP = re.compile(r"--[^\n]*|/\*.*?\*/|'(?:[^']|'')*'", re.DOTALL)


def _star_from(sql: str, parent: str, relation_names: tuple[str, ...] = ()) -> bool:
    """Does the SQL take ``*`` straight from ``parent``? True for a ``select`` whose list has a top-level
    ``*`` (optionally ``distinct``, ``exclude/replace (...)``, other columns) over a from-clause that names the
    parent, or a ``<parent>.*`` / ``<alias>.*`` item, or ``dbt_utils.star(ref('<parent>'))``.
    ``<parent>`` is the model name, its ``ref('x')`` / ``ref('pkg', 'x')`` call, or any name in
    ``relation_names`` (the alias or identifier of its relation). A ``*`` over a CTE or another table is
    fine: that one names its own columns. Comments and string literals are ignored; ``from`` inside
    parentheses (``extract(year from d)``) or after ``distinct`` is not the select's ``from``.
    Works on raw and compiled (``"db"."s"."x"``) SQL."""
    names = "|".join(re.escape(n) for n in dict.fromkeys((parent, *relation_names)) if n)
    sql = _unwrap_event_time_filter(sql)
    ref_ = rf"\{{\{{\s*ref\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"](?:{names})['\"]\s*\)\s*\}}\}}"
    if re.search(rf"star\s*\([^)]*ref\(\s*(?:['\"][^'\"]+['\"]\s*,\s*)?['\"](?:{names})['\"]", sql, re.IGNORECASE):
        return True
    rel_ = rf"(?<![\w\"])(?:{ref_}|(?:\"?\w+\"?\.)*\"?(?:{names})\"?(?![\w\"]))"
    text = _STRIP.sub(lambda m: " " if m.group(0)[0] in "-/" else "''", re.sub(rel_, f" {_PARENT} ", sql, flags=re.IGNORECASE))
    toks = [t.lower() if t[0] != '"' else t for t in re.findall(r'"[^"]*"|\w+|\S', text)]
    return any(_select_reads_parent(toks, i) for i, t in enumerate(toks) if t == "select")


# dbt's --sample / microbatch filter wraps a ref to an event_time model as
# ``(select * from <relation> where <col> >= '…' and <col> < '…') _dbt_et_filter_subq_<name>``.
# That ``*`` is dbt's, not the model's: read it as the bare relation.
_ET_FILTER = re.compile(
    r"\(\s*select\s+\*\s+from\s+((?:\"[^\"]*\"|\w+)(?:\s*\.\s*(?:\"[^\"]*\"|\w+))*)\s+where\s+"
    r"[\w\".]+\s*[<>]=?\s*'[^']*'(?:\s+and\s+[\w\".]+\s*[<>]=?\s*'[^']*')?\s*\)(?:\s*_dbt_et_filter_subq_\w+)?",
    re.IGNORECASE,
)


def _unwrap_event_time_filter(sql: str) -> str:
    return _ET_FILTER.sub(lambda m: m.group(1), sql)


def _select_reads_parent(toks: list[str], i: int) -> bool:
    items: list[list[str]] = [[]]
    depth, j, from_at = 0, i + 1, None
    while j < len(toks):
        t = toks[j]
        if t == "(":
            depth += 1
        elif t == ")":
            depth -= 1
            if depth < 0:
                return False
        elif t == ";" and depth == 0:
            return False
        elif depth == 0 and t == "from" and toks[j - 1] != "distinct":
            from_at = j
            break
        elif depth == 0 and t == ",":
            items.append([])
            j += 1
            continue
        items[-1].append(t)
        j += 1
    if from_at is None:
        return False
    sources: list[str] = []
    depth = 0
    for k in range(from_at + 1, len(toks)):
        t = toks[k]
        if t == "(":
            depth += 1
        elif t == ")":
            depth -= 1
            if depth < 0:
                break
        elif t == ";" and depth == 0 or depth == 0 and t in _FROM_END:
            break
        elif depth == 0:
            sources.append(t)
    names = {_PARENT}
    for k, t in enumerate(sources):
        if t == _PARENT and k + 1 < len(sources):
            nxt = sources[k + 1]
            if nxt == "as" and k + 2 < len(sources):
                nxt = sources[k + 2]
            if nxt not in _NOT_ALIAS and (nxt[0] == '"' or nxt.isidentifier()) and nxt != "as":
                names.add(nxt.strip('"'))
    in_from = _PARENT in sources
    first = items[0]
    if first[:1] in (["distinct"], ["all"]):
        first = items[0] = first[1:]
        if first[:2] == ["on", "("]:
            level = 0
            for n, t in enumerate(first[1:], 1):
                level += (t == "(") - (t == ")")
                if level == 0:
                    items[0] = first[n + 1:]
                    break
    for item in items:
        if item[:1] == ["*"] and (len(item) == 1 or item[1] in ("exclude", "replace", "except")) and in_from:
            return True
        if len(item) >= 3 and item[-2:] == [".", "*"] and item[-3].strip('"') in names:
            return True
    return False


def column_reads(
    edges_by_model: dict[str, list[dict[str, Any]]],
    sql_by_model: dict[str, str | list[str | None] | None] | None = None,
    relation_names: dict[str, tuple[str, ...]] | None = None,
) -> Callable[[str, str], set[str] | None]:
    """``reads(child, parent)``: the parent columns the child may read, ``None`` when unknown.

    Column lineage only covers output columns, so every word of the child's SQL is added
    too (a column used in a ``where`` or ``join``); pass compiled SQL so macro bodies count.
    A model may carry several texts (raw and compiled); the ``*`` check and the words use all of
    them. ``relation_names`` maps a model to the alias/identifier its relation goes by.
    Without SQL, or with a ``*`` taken straight from the parent, the answer is ``None``: the
    child is treated as reading everything.
    """
    sqls = sql_by_model or {}
    rels = relation_names or {}

    def reads(child: str, parent: str) -> set[str] | None:
        raw = sqls.get(child)
        texts = [t for t in ([raw] if isinstance(raw, str) else raw or []) if t]
        if not texts or any(_star_from(t, parent, rels.get(parent, ())) for t in texts):
            return None
        words = {w.lower() for t in texts for w in re.findall(r"\w+", t)}
        edges = edges_by_model.get(child) or []
        return words | {str(e.get("source_column")).lower() for e in edges
                        if str(e.get("source_table", "")).split(".")[-1] == parent and e.get("source_column")}
    return reads


def annotate_column_causes(block: dict[str, Any], edges_by_model: dict[str, list[dict[str, Any]]]) -> None:
    """Tag each changed column with the changed parent columns it reads (``caused_by``)."""
    by_model = {m["model"]: m for m in block["models"]}
    for m in block["models"]:
        edges = edges_by_model.get(m["model"]) or []
        for col in m.get("columns", []):
            if col["status"] != "changed":
                continue
            causes: list[str] = []
            for e in edges:
                if e.get("output_column") != col["name"]:
                    continue
                parent = str(e.get("source_table", "")).split(".")[-1]
                pcol = e.get("source_column")
                hit = next((c for c in (by_model.get(parent) or {}).get("columns", [])
                            if c["name"] == pcol and c["status"] in ("changed", "added", "removed")), None)
                tag = f"{parent}.{pcol}"
                if hit and tag not in causes:
                    causes.append(tag)
            if causes:
                col["caused_by"] = causes


MAX_DIFF_LINES = 3000  # the page filters to the hunks behind the changed columns, so keep the whole diff
MAX_EXPR_CHARS = 1500
MAX_SQL_CHARS = 20000


def clean_sql_diff(raw: str | None) -> tuple[str | None, bool]:
    """Keep the hunks of a ``git diff`` (drop file headers); cap very long diffs.

    Header lines are only dropped *before* the first ``@@``: inside a hunk a deleted SQL
    comment (``-- note``) legitimately looks like ``--- note``.
    """
    if not raw:
        return None, False
    lines = raw.splitlines()
    start = next((i for i, ln in enumerate(lines) if ln.startswith("@@")), None)
    if start is None:
        return None, False
    body = lines[start:]
    return "\n".join(body[:MAX_DIFF_LINES]), len(body) > MAX_DIFF_LINES


def annotate_code(
    block: dict[str, Any],
    edges_by_model: dict[str, list[dict[str, Any]]],
    model_code: dict[str, dict[str, Any]],
) -> None:
    """Attach the code behind each diff.

    * ``code.sql_diff`` – the PR's change to the model's own file (edited models only)
    * ``columns[].code`` – how a changed/new column is computed *today* (kind, expression,
      source columns), from the compiled SQL's column lineage. For a model that was not
      edited this is the answer to "which code made my values move".
    """
    for m in block["models"]:
        info = model_code.get(m["model"]) or {}
        diff, truncated = clean_sql_diff(info.get("sql_diff"))
        sql = None if diff else info.get("sql")  # the full file is only the fallback when there is no diff
        m["code"] = {
            "path": info.get("path"),
            "sql_diff": diff,
            "sql_diff_truncated": truncated,
            "sql": sql[:MAX_SQL_CHARS] if sql else None,
            "sql_truncated": bool(sql and len(sql) > MAX_SQL_CHARS),
        }
        edges = edges_by_model.get(m["model"]) or []
        for col in m.get("columns", []):
            if col["status"] not in ("changed", "added"):
                continue
            mine = [e for e in edges if e.get("output_column") == col["name"]]
            if not mine:
                continue
            exprs = [e["expression"] for e in mine if e.get("expression")]
            srcs: list[str] = []
            for e in mine:
                if e.get("source_column"):
                    tag = f"{str(e.get('source_table', '')).split('.')[-1]}.{e['source_column']}"
                    if tag not in srcs:
                        srcs.append(tag)
            col["code"] = {
                "kind": mine[0].get("transformation") or "unknown",
                "expression": exprs[0][:MAX_EXPR_CHARS] if exprs else None,
                "sources": srcs,
            }


_VOLATILE = re.compile(
    r"\b(?:current_timestamp|now\s*\(\s*\)|clock_timestamp\s*\(\s*\)|statement_timestamp\s*\(\s*\)|localtimestamp)"
    r"\s*(?:\(\s*\d*\s*\))?\s*(?:::\s*\w+(?:\s+\w+)*\s*)?\bas\s+\"?(\w+)\"?",
    re.IGNORECASE,
)


def volatile_columns(sql: str | None) -> list[str]:
    """Columns the model fills with the build time (``current_timestamp as modified_at``).

    They differ on every build by construction, so comparing them only buries the real diff.
    """
    return sorted({m.group(1) for m in _VOLATILE.finditer(sql or "")})


def summarize(block: dict[str, Any]) -> dict[str, Any]:
    ms = block["models"]
    return {
        "diffed": len(ms),
        "skipped": len(block["skipped"]),
        "with_changes": sum(1 for m in ms if m["status"] in ("changed", "new")),
        "identical": sum(1 for m in ms if m["status"] == "identical"),
        "errors": sum(1 for m in ms if m["status"] == "error"),
        "dup_key_models": sum(1 for m in ms if m.get("dup_keys")),
        "rows_changed": sum(m["rows_changed"] for m in ms),
        "rows_added": sum(m["rows_added"] for m in ms),
        "rows_removed": sum(m["rows_removed"] for m in ms),
        "rows_prod_only": sum(m.get("rows_prod_only") or 0 for m in ms),
    }


def build_datadiff_payload(
    run: Run,
    *,
    models: set[str],
    edges: list[dict[str, str]],
    modified: set[str],
    relation_for: Callable[[str], tuple[tuple[str, str] | None, tuple[str, str]]],
    key_for: Callable[[str], str | None],
    dialect: str = "postgres",
    row_limit: int = DEFAULT_ROW_LIMIT,
    max_rows: int = DEFAULT_MAX_ROWS,
    sample_mod: int = DEFAULT_SAMPLE_MOD,
    column_edges: dict[str, list[dict[str, Any]]] | None = None,
    round_decimals: int | None = None,
    key_source_for: Callable[[str], str | None] | None = None,
    model_code: dict[str, dict[str, Any]] | None = None,
    exclude_for: Callable[[str], dict[str, str]] | None = None,
    ci_partial: bool = False,
) -> dict[str, Any]:
    def one(m: str) -> dict[str, Any]:
        started = time.monotonic()
        res = _one(m)
        progress("datadiff", m, started, res.get("status"))
        return res

    def _one(m: str) -> dict[str, Any]:
        try:
            prod, ci = relation_for(m)
        except Exception as exc:  # noqa: BLE001 — a model that cannot be located must not sink the others
            return {
                "model": m, "key": key_for(m), "key_source": None, "round_decimals": None,
                "status": "error", "rows_prod": None, "rows_ci": None, "rows_same": 0,
                "rows_changed": 0, "rows_added": 0, "rows_removed": 0, "rows_prod_only": 0, "columns": [], "rows": [],
                "sampled": None, "dup_keys": None, "identical_by_hash": False, "error": str(exc),
                "where": None,
            }
        res = diff_model(run, model=m, prod=prod, ci=ci, primary_key=key_for(m),
                         dialect=dialect, row_limit=row_limit, max_rows=max_rows,
                         sample_mod=sample_mod, round_decimals=round_decimals,
                         key_source=key_source_for(m) if key_source_for else None,
                         exclude_columns=exclude_for(m) if exclude_for else None,
                         ci_partial=ci_partial)
        if ci_partial and res.get("rows_changed"):
            res["partial_values_warning"] = True
        return res

    sql_by_model = {m: [(info or {}).get("compiled_sql"), (info or {}).get("sql")]
                    for m, info in (model_code or {}).items()}
    relation_names = {m: tuple(n for n in ((info or {}).get("alias"), (info or {}).get("identifier")) if n)
                      for m, info in (model_code or {}).items()}
    block = walk(models, edges, modified, one,
                 reads=column_reads(column_edges or {}, sql_by_model, relation_names))
    annotate_column_causes(block, column_edges or {})
    annotate_code(block, column_edges or {}, model_code or {})
    block["enabled"] = True
    block["ci_partial"] = ci_partial
    block["summary"] = summarize(block)
    return block
