"""Per changed dbt test: run its SQL on the CI build and on prod, and the old version on prod.

A dbt data test is a query that returns failing rows. For every test a PR edits this
module runs that query itself — whether or not slim CI ran the test — and compares
the result rows:

* **CI vs prod** — the PR's test SQL on the tables this PR built (``ci_db``) against
  the same SQL on the prod tables. Tables of unmodified models read prod on both sides;
  a modified model without a CI table makes the CI side an error.
* **old vs new** — the test as it is on the base branch against the PR's version, both
  on prod tables. The old version is a copy of the base-branch file that CI compiles
  next to the new one under the name ``<old_prefix><test name>``.

Every query runs in one DuckDB connection with the CI build file attached as
``ci_db`` and prod attached read-only as ``prod_pg`` (and/or ``prod_cache``).
Relation names in the compiled SQL are rewritten by (schema, table) to those
catalogs; a name that cannot be placed is an error, never a silent wrong table.

Limits (keys in the ``cfg`` mapping): ``test_diff_timeout_s`` is the time-out per side
query, ``test_diff_max_rows`` the failing rows kept per side and ``test_diff_max_tests``
the number of changed tests that are run. Worst case the run takes
``test_diff_max_tests`` x 3 sides x ``test_diff_timeout_s`` (defaults: 5 x 3 x 120 s = 30 min).
The time-out bounds Postgres through ``statement_timeout`` in the prod DSN and DuckDB
through an interrupt.
"""
from __future__ import annotations

import re
import threading
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from pathlib import Path
from typing import Any, Callable

from .datadiff import _jsonable, clean_sql_diff, lit, q

Rel = tuple[str, str, str]  # (catalog, schema, table)
Run = Callable[[str], list[dict[str, Any]]]

DEFAULT_ROW_LIMIT = 100
DEFAULT_MAX_TESTS = 5
DEFAULT_MAX_ROWS = 1_000_000
DEFAULT_OLD_PREFIX = "ci_old__"
DEFAULT_TIMEOUT_S = 120.0

_PASSWORD_RE = re.compile(r"password\s*=\s*\S+", re.IGNORECASE)


def scrub_dsn(message: str, dsn: str | None) -> str:
    """Drop the connection string (and any ``password=...``) from an exception text before it is shown."""
    if dsn:
        message = message.replace(dsn, "<dsn>")
    return _PASSWORD_RE.sub("password=<hidden>", message)


def with_statement_timeout(dsn: str, seconds: float) -> str:
    """The DSN with ``-c statement_timeout=<ms>`` in its libpq ``options``; an existing ``options`` is kept and extended."""
    opt = f"-c statement_timeout={max(1, int(seconds * 1000))}"
    if re.match(r"^postgres(ql)?://", dsn, re.IGNORECASE):
        parts = urlsplit(dsn)
        pairs = parse_qsl(parts.query, keep_blank_values=True)
        merged = [(k, f"{v} {opt}" if k == "options" else v) for k, v in pairs]
        if not any(k == "options" for k, _ in pairs):
            merged.append(("options", opt))
        query = urlencode(merged, quote_via=quote)
        return urlunsplit((parts.scheme, parts.netloc, parts.path, query, parts.fragment))
    m = re.search(r"""(^|\s)options\s*=\s*(?:'((?:[^'\\]|\\.)*)'|(\S+))""", dsn)
    if m:
        old = m.group(2) if m.group(2) is not None else m.group(3)
        return f"{dsn[:m.start()]}{m.group(1)}options='{old} {opt}'{dsn[m.end():]}"
    return f"{dsn.rstrip()} options='{opt}'"


def is_timeout_error(exc: BaseException) -> bool:
    return "statement timeout" in str(exc).lower()


_REL_RE = re.compile(r'"([^"]+)"\."([^"]+)"\."([^"]+)"')


def _split_relation(relation_name: str | None) -> tuple[str, str] | None:
    if not relation_name:
        return None
    parts = [p for p in str(relation_name).replace('"', "").split(".") if p]
    return (parts[-2].lower(), parts[-1].lower()) if len(parts) >= 2 else None


def _relations(manifest: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """unique_id → (schema, table) for every model, seed, snapshot and source with a relation."""
    out: dict[str, tuple[str, str]] = {}
    for uid, node in {**manifest.get("nodes", {}), **manifest.get("sources", {})}.items():
        if uid.split(".")[0] not in {"model", "seed", "snapshot", "source"}:
            continue
        st = _split_relation(node.get("relation_name"))
        if st:
            out[uid] = st
    return out


def relation_index(*manifests: dict[str, Any]) -> dict[tuple[str, str], str]:
    """(schema, table) as it can appear in compiled SQL → unique_id, over all manifests given."""
    index: dict[tuple[str, str], str] = {}
    for m in manifests:
        for uid, st in _relations(m).items():
            index.setdefault(st, uid)
    return index


class Placer:
    """Decides which catalog a resource is read from on each side."""

    def __init__(
        self,
        *,
        exists: Callable[[str, str, str], bool],
        current: dict[str, Any],
        prod_baseline: dict[str, Any],
        ci_catalog: str | None,
        prod_catalogs: list[str],
        modified: set[str] | None = None,
    ) -> None:
        self.modified = modified or set()
        self.exists = exists
        self.ci_rel = _relations(current)
        self.prod_rel = _relations(prod_baseline)
        self.ci_catalog = ci_catalog
        self.prod_catalogs = prod_catalogs

    def prod(self, uid: str, seen: tuple[str, str]) -> Rel | None:
        # `seen` comes from the CI compilation: only trust it for what prod also has (baseline models, sources),
        # or a CI schema that happens to exist on prod would be read as the prod table of a new model.
        known = uid in self.prod_rel or uid.startswith("source.")
        for st in [self.prod_rel.get(uid), seen if known else None]:
            if not st:
                continue
            for cat in self.prod_catalogs:
                if self.exists(cat, *st):
                    return (cat, *st)
        return None

    def ci(self, uid: str, seen: tuple[str, str]) -> Rel | None:
        st = self.ci_rel.get(uid)
        if self.ci_catalog and st and not uid.startswith("source.") and self.exists(self.ci_catalog, *st):
            return (self.ci_catalog, *st)
        if uid in self.modified:
            # The PR changed this model, so prod is not a stand-in for its CI table.
            return None
        return self.prod(uid, seen)


def rewrite(sql: str, index: dict[tuple[str, str], str], place: Callable[[str, tuple[str, str]], Rel | None]) -> tuple[str, list[str], set[str]]:
    """Point every quoted 3-part relation at its catalog. Returns (sql, unmapped names, uids placed in ci_db)."""
    unmapped: list[str] = []
    used: set[str] = set()

    def sub(m: re.Match[str]) -> str:
        seen = (m.group(2).lower(), m.group(3).lower())
        uid = index.get(seen)
        rel = place(uid, seen) if uid else None
        if rel is None:
            unmapped.append(m.group(0))
            return m.group(0)
        used.add(f"{rel[0]}:{uid}")
        return ".".join(q(p) for p in rel)

    return _REL_RE.sub(sub, sql), unmapped, used


def _strip(sql: str) -> str:
    return sql.strip().rstrip(";").strip()


def _materialize(run: Run, name: str, sql: str, max_rows: int) -> dict[str, Any]:
    run(f"create or replace temp table {q(name)} as select * from (\n{_strip(sql)}\n) as t limit {max_rows + 1}")
    n = int(run(f"select count(*) as n from {q(name)}")[0]["n"])
    cols = [r["column_name"] for r in run(f"describe {q(name)}")]
    return {"failures": min(n, max_rows), "truncated": n > max_rows, "columns": cols, "error": None}


class Limit:
    """Deadline per side query: after ``seconds`` it calls ``interrupt`` (``conn.interrupt``)."""

    def __init__(self, seconds: float, interrupt: Callable[[], None]) -> None:
        self.seconds, self.interrupt = seconds, interrupt

    def guard(self, fn: Callable[[], Any]) -> Any:
        lock = threading.Lock()
        state = {"done": False, "fired": False}

        def fire() -> None:
            with lock:
                if state["done"]:
                    return
                state["fired"] = True
                self.interrupt()

        timer = threading.Timer(self.seconds, fire)
        timer.daemon = True
        timer.start()
        try:
            return fn()
        except Exception as exc:
            if state["fired"] or is_timeout_error(exc):
                raise TimeoutError(f"time-out after {self.seconds:g} s") from exc
            raise
        finally:
            with lock:
                state["done"] = True
            timer.cancel()


def run_side(run: Run, name: str, sql: str, *, row_limit: int, max_rows: int, limit: Limit | None = None) -> dict[str, Any]:
    try:
        side = limit.guard(lambda: _materialize(run, name, sql, max_rows)) if limit else _materialize(run, name, sql, max_rows)
    except Exception as exc:  # noqa: BLE001 — one side failing must not sink the page
        return {"failures": None, "truncated": False, "columns": [], "rows": [], "error": scrub_dsn(str(exc).strip(), None)}
    side["rows"] = [{k: _jsonable(v) for k, v in r.items()} for r in run(f"select * from {q(name)} limit {row_limit}")]
    return side


def compare(run: Run, a: str, b: str, sa: dict[str, Any], sb: dict[str, Any], *, row_limit: int) -> dict[str, Any] | None:
    """Rows of ``a`` vs ``b`` as multisets. ``added`` = only in b, ``removed`` = only in a."""
    if sa.get("error") or sb.get("error"):
        return None
    if {c.lower() for c in sa["columns"]} != {c.lower() for c in sb["columns"]}:
        return {"same_columns": False, "identical": False, "only_a": None, "only_b": None, "both": None, "rows": [],
                "columns_a": sa["columns"], "columns_b": sb["columns"]}
    if sa["truncated"] or sb["truncated"]:
        return {"same_columns": True, "identical": None, "only_a": None, "only_b": None, "both": None, "rows": [],
                "columns_a": sa["columns"], "columns_b": sa["columns"],
                "note": "a side has more failing rows than were kept (truncated), so the two sides cannot be compared"}
    cols = ", ".join(f"{q(c)} as {q(c)}" for c in sa["columns"])
    only_a = f"select {cols} from {q(a)} except all select {cols} from {q(b)}"
    only_b = f"select {cols} from {q(b)} except all select {cols} from {q(a)}"
    na = int(run(f"select count(*) as n from ({only_a}) x")[0]["n"])
    nb = int(run(f"select count(*) as n from ({only_b}) x")[0]["n"])
    rows = [{"kind": "removed", "values": {k: _jsonable(v) for k, v in r.items()}} for r in run(f"{only_a} limit {row_limit}")]
    rows += [{"kind": "added", "values": {k: _jsonable(v) for k, v in r.items()}} for r in run(f"{only_b} limit {row_limit}")]
    return {"same_columns": True, "identical": na == 0 and nb == 0, "only_a": na, "only_b": nb,
            "both": sa["failures"] - na, "rows": rows, "columns_a": sa["columns"], "columns_b": sa["columns"]}


def _kind(uid: str, node: dict[str, Any]) -> str:
    if uid.startswith("unit_test."):
        return "unit"
    return "generic" if node.get("test_metadata") else "singular"


def diff_test(
    run: Run,
    *,
    uid: str,
    node: dict[str, Any],
    old_node: dict[str, Any] | None,
    index: dict[tuple[str, str], str],
    placer: Placer,
    slot: int,
    row_limit: int,
    max_rows: int,
    sql_diff: str | None,
    limit: Limit | None = None,
    existed_on_base: bool = False,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "name": node.get("name", uid), "unique_id": uid, "kind": _kind(uid, node),
        "path": node.get("original_file_path"),
        "severity": str(((node.get("config") or {}).get("severity")) or "") or None,
        "models": sorted(d.split(".")[-1] for d in (node.get("depends_on") or {}).get("nodes", []) if d.startswith("model.")),
        "status": "compared", "reason": None, "reads_rebuilt": [],
        "ci": None, "prod": None, "old": None, "ci_vs_prod": None, "old_vs_new": None,
    }
    sql_text, truncated = clean_sql_diff(sql_diff)
    out["sql_diff"], out["sql_diff_truncated"] = sql_text, truncated
    if out["kind"] == "unit":
        out.update(status="skipped", reason="unit test — runs on fixture rows, not on warehouse tables")
        return out
    sql = node.get("compiled_code")
    if not sql:
        out.update(status="skipped", reason="no compiled SQL for this test (CI did not compile it)")
        return out

    prod_sql, bad_p, _ = rewrite(sql, index, placer.prod)
    ci_sql, bad_c, used = rewrite(sql, index, placer.ci)
    if bad_p and bad_c:
        out.update(status="error", reason="cannot place relation(s) in CI or prod: " + ", ".join(sorted(set(bad_p + bad_c))[:5]))
        return out
    rebuilt = sorted(u.split(":", 1)[1].split(".")[-1] for u in used if u.startswith(f"{placer.ci_catalog}:"))
    out["reads_rebuilt"] = rebuilt

    def unavailable(why: str, names: list[str]) -> dict[str, Any]:
        return {"failures": None, "truncated": False, "columns": [], "rows": [],
                "error": f"{why}: " + ", ".join(sorted(set(names))[:5])}

    t_prod, t_ci, t_old = f"td{slot}_prod", f"td{slot}_ci", f"td{slot}_old"
    if bad_p:
        out["prod"] = unavailable("cannot place relation(s) on prod (a model this PR adds?)", bad_p)
        out["ci"] = run_side(run, t_ci, ci_sql, row_limit=row_limit, max_rows=max_rows, limit=limit)
    elif bad_c:
        out["prod"] = run_side(run, t_prod, prod_sql, row_limit=row_limit, max_rows=max_rows, limit=limit)
        out["ci"] = unavailable("cannot place relation(s) in the CI build (not built)", bad_c)
    else:
        out["prod"] = run_side(run, t_prod, prod_sql, row_limit=row_limit, max_rows=max_rows, limit=limit)
        if rebuilt:
            out["ci"] = run_side(run, t_ci, ci_sql, row_limit=row_limit, max_rows=max_rows, limit=limit)
            out["ci_vs_prod"] = compare(run, t_prod, t_ci, out["prod"], out["ci"], row_limit=row_limit)
        else:
            # Reads no model this PR changed: the result is the prod result by construction.
            out["ci"] = out["prod"]
            if not out["prod"].get("error"):
                out["ci_vs_prod"] = {"same_columns": True, "identical": True, "only_a": 0, "only_b": 0,
                                     "both": out["prod"]["failures"], "rows": [], "columns_a": out["prod"]["columns"],
                                     "columns_b": out["prod"]["columns"], "note": "reads no table this PR rebuilt"}
    if bad_p:
        out["ci_vs_prod"] = None

    old_sql = (old_node or {}).get("compiled_code")
    if bad_p:
        out["old_note"] = "old vs new is not compared: the new test cannot run on prod"
    elif old_node is None:
        if out["kind"] != "singular":
            out["old_note"] = "generic test — the base-branch version is not compiled, so old vs new is not compared"
        elif existed_on_base:
            out["old_note"] = "the test exists on the base branch, but its base-branch version could not be compiled"
        else:
            out["old_note"] = "new test (no running version on the base branch)"
    elif not old_sql:
        out["old_note"] = "the base-branch version was not compiled"
    else:
        old_prod_sql, bad_o, _ = rewrite(old_sql, index, placer.prod)
        if bad_o:
            out["old"] = {"failures": None, "truncated": False, "columns": [], "rows": [],
                          "error": "cannot place relation(s) on prod: " + ", ".join(sorted(set(bad_o))[:5])}
        else:
            out["old"] = run_side(run, t_old, old_prod_sql, row_limit=row_limit, max_rows=max_rows, limit=limit)
            out["old_vs_new"] = compare(run, t_old, t_prod, out["old"], out["prod"], row_limit=row_limit)
    if any((out.get(s) or {}).get("error") for s in ("prod", "ci", "old")):
        out["status"] = "error"
    return out


def build_test_diffs(
    run: Run,
    *,
    test_uids: list[str],
    tests_manifest: dict[str, Any],
    current: dict[str, Any],
    prod_baseline: dict[str, Any],
    exists: Callable[[str, str, str], bool],
    ci_catalog: str | None,
    prod_catalogs: list[str],
    sql_diff_for: Callable[[str | None], str | None] = lambda _p: None,
    row_limit: int = DEFAULT_ROW_LIMIT,
    max_tests: int = DEFAULT_MAX_TESTS,
    max_rows: int = DEFAULT_MAX_ROWS,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    interrupt: Callable[[], None] | None = None,
    old_prefix: str = DEFAULT_OLD_PREFIX,
    modified_models: set[str] | None = None,
    base_test_uids: set[str] | None = None,
) -> dict[str, Any]:
    nodes = {**current.get("nodes", {}), **tests_manifest.get("nodes", {})}
    unit = current.get("unit_tests") or {}
    old_by_name = {n.get("name", "")[len(old_prefix):]: n for u, n in tests_manifest.get("nodes", {}).items()
                   if u.startswith("test.") and str(n.get("name", "")).startswith(old_prefix)}
    index = relation_index(tests_manifest, current, prod_baseline)
    placer = Placer(exists=exists, current=current, prod_baseline=prod_baseline,
                    ci_catalog=ci_catalog, prod_catalogs=prod_catalogs, modified=modified_models)
    limit = Limit(timeout_s, interrupt) if interrupt else None
    tests: list[dict[str, Any]] = []
    for slot, uid in enumerate(sorted(test_uids)):
        node = nodes.get(uid) or unit.get(uid) or {"name": uid}
        if slot >= max_tests:
            tests.append({"name": node.get("name", uid), "unique_id": uid, "status": "skipped",
                          "reason": f"only the first {max_tests} changed tests are run"})
            continue
        try:
            tests.append(diff_test(
                run, uid=uid, node=node, old_node=old_by_name.get(node.get("name", "")), index=index,
                placer=placer, slot=slot, row_limit=row_limit, max_rows=max_rows, limit=limit,
                sql_diff=sql_diff_for(node.get("original_file_path")),
                existed_on_base=uid in (base_test_uids or set()),
            ))
        except Exception as exc:  # noqa: BLE001 — one test must not sink the others
            tests.append({"name": node.get("name", uid), "unique_id": uid, "status": "error", "reason": scrub_dsn(str(exc), None)})
    return {"enabled": True, "reason": None, "tests": tests}


def build(
    *,
    test_uids: list[str],
    tests_manifest: dict[str, Any],
    current: dict[str, Any],
    prod_baseline: dict[str, Any],
    cfg: dict[str, Any],
    dsn: str | None,
    duckdb_path: Path | None,
    prod_duckdb_path: Path | None,
    sql_diff_for: Callable[[str | None], str | None] = lambda _p: None,
    modified_models: set[str] | None = None,
    base_test_uids: set[str] | None = None,
) -> dict[str, Any]:
    """Open the DuckDB connection (CI file + prod attach) and run :func:`build_test_diffs`."""
    if not test_uids:
        return {"enabled": False, "reason": "no changed tests", "tests": []}
    try:
        import duckdb

        conn = duckdb.connect(":memory:")
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": str(exc), "tests": []}
    try:
        ci_catalog = None
        if duckdb_path and Path(duckdb_path).exists():
            conn.execute(f"ATTACH {lit(str(duckdb_path))} AS ci_db (READ_ONLY)")
            ci_catalog = "ci_db"
        prod_catalogs: list[str] = []
        pg_err = None
        timeout_s = float(cfg.get("test_diff_timeout_s", DEFAULT_TIMEOUT_S))
        if dsn:
            try:
                conn.execute("INSTALL postgres; LOAD postgres;")
                conn.execute(f"ATTACH {lit(with_statement_timeout(dsn, timeout_s))} AS prod_pg (TYPE POSTGRES, READ_ONLY)")
                prod_catalogs.append("prod_pg")
            except Exception as exc:  # noqa: BLE001
                pg_err = scrub_dsn(scrub_dsn(str(exc), dsn), with_statement_timeout(dsn, timeout_s))
        if prod_duckdb_path and Path(prod_duckdb_path).exists():
            conn.execute(f"ATTACH {lit(str(prod_duckdb_path))} AS prod_cache (READ_ONLY)")
            prod_catalogs.append("prod_cache")
        if not prod_catalogs:
            return {"enabled": False, "reason": pg_err or "no prod source (no pg dsn or prod duckdb cache)", "tests": []}

        def run(sql: str) -> list[dict[str, Any]]:
            cur = conn.execute(sql)
            cols = [d[0] for d in (cur.description or ())]
            return [dict(zip(cols, row)) for row in cur.fetchall()]

        def exists(catalog: str, schema: str, table: str) -> bool:
            return conn.execute(
                "select 1 from information_schema.tables where table_catalog = ? "
                "and lower(table_schema) = ? and lower(table_name) = ? limit 1",
                [catalog, schema.lower(), table.lower()],
            ).fetchone() is not None

        return build_test_diffs(
            run, test_uids=test_uids, tests_manifest=tests_manifest, current=current,
            prod_baseline=prod_baseline, exists=exists, ci_catalog=ci_catalog, prod_catalogs=prod_catalogs,
            sql_diff_for=sql_diff_for, modified_models=modified_models, base_test_uids=base_test_uids,
            row_limit=int(cfg.get("test_diff_row_limit", DEFAULT_ROW_LIMIT)),
            max_tests=int(cfg.get("test_diff_max_tests", DEFAULT_MAX_TESTS)),
            max_rows=int(cfg.get("test_diff_max_rows", DEFAULT_MAX_ROWS)),
            timeout_s=timeout_s, interrupt=conn.interrupt,
            old_prefix=str(cfg.get("test_diff_old_prefix", DEFAULT_OLD_PREFIX)),
        )
    except Exception as exc:  # noqa: BLE001
        return {"enabled": False, "reason": scrub_dsn(str(exc), dsn), "tests": []}
    finally:
        conn.close()
