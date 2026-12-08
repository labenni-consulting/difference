#!/usr/bin/env python3
"""Self-contained demo of the Data diff tab — no warehouse, no VPN.

Builds two tiny schemas (``prod`` and ``ci``) in an in-memory DuckDB with a small
retail-shaped chain, runs the *real* diff engine over it and serves the resulting
``/ci`` page. The figures are synthetic; the code path is the production one.

    PYTHONPATH=scripts/ci uv run python -m ci_impact.demo [--port 8765] [--out page.html]
"""
from __future__ import annotations

import argparse
import copy
import http.server
import json
import socketserver
import threading
from pathlib import Path

from . import datadiff as D
from . import testdiff as T
from .enrich_ai import apply_ai_results
from .render import render_page

FIXTURE = Path(__file__).resolve().parent / "assets" / "payload_sample.json"

# model -> (primary key, edited in the PR?)
MODELS = {
    "dim_item": ("item_no", True),
    "dim_location": ("location_code", False),
    "fct_sales_line": ("line_id", False),
    "agg_sales_daily_group": ("sale_date, artikelgroep_name", False),
    "exp_sales_feed": ("line_id", False),
    "exp_feed_summary": ("sale_date", False),
    "agg_stock_snapshot": ("location_code", False),
    "mart_item_outlet": ("item_no", True),
}
EDGES = [
    ("dim_item", "fct_sales_line"), ("dim_location", "fct_sales_line"),
    ("fct_sales_line", "agg_sales_daily_group"), ("fct_sales_line", "exp_sales_feed"),
    ("exp_sales_feed", "exp_feed_summary"), ("dim_location", "agg_stock_snapshot"),
    ("dim_item", "mart_item_outlet"),
]


def _seed(con) -> None:
    con.execute("create schema prod; create schema ci")
    items = (
        "select i as item_no, 'ITM' || lpad(cast(i as varchar), 5, '0') as sku, timestamp '2026-10-01 00:00:00' as loaded_at, "
        "case i % 4 when 0 then 'Schoenen' when 1 then 'Tassen' when 2 then 'Kleding' else 'Accessoires' end as artikelgroep_name, "
        "cast(19.95 + (i % 40) as decimal(10,2)) as unit_price from range(1, 1201) t(i)"
    )
    con.execute(f"create table prod.dim_item as {items}")
    # CI: 'Schoenen' split into 'Sneakers' for every 3rd shoe, 12 items dropped, 15 added, new column
    con.execute(
        "create table ci.dim_item as select item_no, sku, timestamp '2026-11-01 08:30:00' as loaded_at, "
        "case when artikelgroep_name = 'Schoenen' and item_no % 3 = 0 then 'Sneakers' else artikelgroep_name end as artikelgroep_name, "
        "case when item_no % 200 = 0 then null else unit_price end as unit_price, (item_no % 25 = 0) as is_outlet "
        "from prod.dim_item where item_no > 12 "
        "union all select 1200 + i, 'ITM' || lpad(cast(1200 + i as varchar), 5, '0'), timestamp '2026-11-01 08:30:00', 'Sneakers', 59.95, false from range(1, 16) t(i)"
    )
    loc = "select 'L' || lpad(cast(i as varchar), 2, '0') as location_code, 'Winkel ' || i as location_name from range(1, 13) t(i)"
    con.execute(f"create table prod.dim_location as {loc}")
    con.execute("create table ci.dim_location as select * from prod.dim_location")
    con.execute(
        "create table prod.fct_sales_line as select l as line_id, 1 + (l * 7) % 1200 as item_no, "
        "'L' || lpad(cast(1 + (l % 12) as varchar), 2, '0') as location_code, "
        "date '2026-10-01' + cast(l % 28 as integer) as sale_date, "
        "cast(((l * 13) % 90) + 9.95 as decimal(12,2)) as amt_net from range(1, 6001) t(l)"
    )
    # CI: lines of removed items disappear, lines of 'Sneakers' items get a 5 % price correction
    con.execute(
        "create table ci.fct_sales_line as select p.line_id, p.item_no, p.location_code, p.sale_date, "
        "case when i.artikelgroep_name = 'Sneakers' then cast(round(p.amt_net * 1.05, 2) as decimal(12,2)) else p.amt_net end as amt_net "
        "from prod.fct_sales_line p join ci.dim_item i using (item_no)"
    )
    for env in ("prod", "ci"):
        con.execute(
            f"create table {env}.agg_sales_daily_group as select f.sale_date, i.artikelgroep_name, "
            f"sum(f.amt_net) as amt_net, count(*) as cnt_lines "
            f"from {env}.fct_sales_line f join {env}.dim_item i using (item_no) group by 1, 2"
        )
        # the feed only exposes columns (and items) the PR cannot move → identical in CI
        con.execute(f"create table {env}.exp_sales_feed as select line_id, location_code, sale_date from {env}.fct_sales_line where item_no > 12")
        con.execute(f"create table {env}.exp_feed_summary as select sale_date, count(*) as cnt from {env}.exp_sales_feed group by 1")
        con.execute(f"create table {env}.agg_stock_snapshot as select location_code, 100 as qty from {env}.dim_location")
    con.execute("create table ci.mart_item_outlet as select item_no, sku, unit_price from ci.dim_item where is_outlet")


KEY_SOURCE = {
    "dim_item": "column_constraint", "dim_location": "column_constraint", "fct_sales_line": "column_constraint",
    "agg_sales_daily_group": "unique_combination_test", "exp_sales_feed": "unique_test",
    "exp_feed_summary": "unique_test", "agg_stock_snapshot": "unique_test", "mart_item_outlet": "unique_test",
}


def _edge(out, table, col, kind="passthrough", expr=""):
    return {"output_column": out, "source_table": f"dbt_prod_marts.{table}", "source_column": col,
            "transformation": kind, "expression": expr}


COLUMN_EDGES = {
    "dim_item": [
        _edge("artikelgroep_name", "stg_item", "group_name", "derived",
              "CASE WHEN group_name = 'Schoenen' AND item_no % 3 = 0 THEN 'Sneakers' ELSE group_name END"),
        _edge("unit_price", "stg_item", "unit_price", "derived",
              "CASE WHEN item_no % 200 = 0 THEN NULL ELSE unit_price END"),
        _edge("is_outlet", "stg_item", "item_no", "derived", "item_no % 25 = 0"),
    ],
    "fct_sales_line": [
        _edge("amt_net", "dim_item", "artikelgroep_name", "derived",
              "CASE WHEN i.artikelgroep_name = 'Sneakers'\n     THEN ROUND(p.amt_net * 1.05, 2)\n     ELSE p.amt_net END"),
        _edge("item_no", "dim_item", "item_no"),
    ],
    "mart_item_outlet": [_edge(c, "dim_item", c) for c in ("item_no", "sku", "unit_price")],
    "agg_sales_daily_group": [
        _edge("artikelgroep_name", "dim_item", "artikelgroep_name"),
        _edge("amt_net", "fct_sales_line", "amt_net", "aggregated", "SUM(f.amt_net)"),
        _edge("cnt_lines", "fct_sales_line", "line_id", "aggregated", "COUNT(*)"),
    ],
}

DEMO_NEW_FILE_DIFF = """diff --git a/models/marts/core/mart_item_outlet.sql b/models/marts/core/mart_item_outlet.sql
new file mode 100644
index 0000000..a1b2c3d
--- /dev/null
+++ b/models/marts/core/mart_item_outlet.sql
@@ -0,0 +1,6 @@
+select
+    item_no,
+    sku,
+    unit_price
+from {{ ref('dim_item') }}
+where is_outlet
"""

DEMO_SQL = {
    "fct_sales_line": "select p.line_id, p.item_no, p.location_code, p.sale_date,\n       case when i.artikelgroep_name = 'Sneakers'\n            then round(p.amt_net * 1.05, 2) else p.amt_net end as amt_net\nfrom {{ ref('stg_sales_line') }} p\njoin {{ ref('dim_item') }} i using (item_no)",
    "agg_sales_daily_group": "select f.sale_date, i.artikelgroep_name, sum(f.amt_net) as amt_net, count(*) as cnt_lines\nfrom {{ ref('fct_sales_line') }} f\njoin {{ ref('dim_item') }} i using (item_no)\ngroup by 1, 2",
    "exp_sales_feed": "select line_id, location_code, sale_date\nfrom {{ ref('fct_sales_line') }}\nwhere item_no > 12",
}

# Illustrative `git diff` of the one edited model (the demo has no real repository).
DEMO_SQL_DIFF = """diff --git a/models/marts/core/dim_item.sql b/models/marts/core/dim_item.sql
index 3f2a1b0..8c9d4e1 100644
--- a/models/marts/core/dim_item.sql
+++ b/models/marts/core/dim_item.sql
@@ -8,9 +8,14 @@ select
     item_no,
     sku,
-    group_name as artikelgroep_name,
-    unit_price
+    case
+        when group_name = 'Schoenen' and item_no % 3 = 0 then 'Sneakers'
+        else group_name
+    end as artikelgroep_name,
+    case when item_no % 200 = 0 then null else unit_price end as unit_price,
+    (item_no % 25 = 0) as is_outlet
 from {{ ref('stg_item') }}
-where item_no > 0
+-- items 1-12 are discontinued
+where item_no > 12
"""



DEMO_AI = [
    {
        "model": "dim_item",
        "summary": "Dit PR splitst elk derde schoenartikel af naar de nieuwe groep `Sneakers`, filtert uitlopende artikelen (`item_no <= 12`) weg en voegt 15 nieuwe sneakers plus de vlag `is_outlet` toe.",
        "columns": [
            {"name": "artikelgroep_name", "explanation": "Elk derde artikel uit `Schoenen` verhuist door de aangepaste CASE-expressie naar `Sneakers`."},
            {"name": "unit_price", "explanation": "Zes artikelen (`item_no % 200 = 0`) krijgen nu expliciet `NULL` als stuksprijs."},
            {"name": "is_outlet", "explanation": "Nieuwe booleaanse kolom die elk 25e artikel als outlet-artikel markeert."},
        ],
    },
    {
        "model": "mart_item_outlet",
        "summary": "Nieuwe mart-tabel met uitsluitend artikelen waarvoor de nieuwe vlag `is_outlet` aan staat.",
        "columns": [
            {"name": "item_no", "explanation": "Sleutel van het outlet-artikel uit `dim_item`."},
            {"name": "sku", "explanation": "Artikelcode overgenomen voor alle gefilterde outlet-artikelen."},
            {"name": "unit_price", "explanation": "Stuksprijs van het outlet-artikel vanuit `dim_item`."},
        ],
    },
    {
        "model": "fct_sales_line",
        "summary": "Geen eigen SQL-wijziging; de verkoopregels veranderen doordat uitlopende artikelen uit `dim_item` wegvallen (−60 regels) en `Sneakers`-regels een prijscorrectie van +5% krijgen.",
        "columns": [
            {"name": "amt_net", "explanation": "Nettobedrag stijgt met 5% op verkoopregels waarvan het artikel nu onder `Sneakers` valt."},
        ],
    },
    {
        "model": "agg_sales_daily_group",
        "summary": "Dagomzet per artikelgroep verschuift door de afsplitsing van `Sneakers` (+28 groepsrijen) en de 5% hogere nettobedragen in `fct_sales_line`.",
        "columns": [
            {"name": "amt_net", "explanation": "Dagomzet op `Schoenen` daalt doordat een derde van de omzet naar de nieuwe `Sneakers`-rijen verschuift."},
            {"name": "cnt_lines", "explanation": "Regelaantallen per dag verdelen zich nu over `Schoenen` en `Sneakers`, minus de weggevallen artikelen."},
        ],
    },
]


DEMO_TEST = "assert_item_price_in_range"
DEMO_TEST_NEW = """select item_no, artikelgroep_name, unit_price
from "memory"."ci"."dim_item"
where unit_price > 55 or unit_price is null"""
DEMO_TEST_OLD = """select item_no, artikelgroep_name, unit_price
from "memory"."ci"."dim_item"
where unit_price > 58"""
DEMO_TEST_DIFF = """@@ -1,3 +1,3 @@
 select item_no, artikelgroep_name, unit_price
 from {{ ref('dim_item') }}
-where unit_price > 58
+where unit_price > 55 or unit_price is null"""


def _demo_test_diffs(run, exists) -> dict:
    uid = f"test.demo.{DEMO_TEST}"
    tests_manifest = {"nodes": {
        uid: {"name": DEMO_TEST, "original_file_path": f"tests/{DEMO_TEST}.sql", "compiled_code": DEMO_TEST_NEW,
              "config": {"severity": "error"}, "depends_on": {"nodes": ["model.demo.dim_item"]}},
        f"test.demo.ci_old__{DEMO_TEST}": {"name": f"ci_old__{DEMO_TEST}", "compiled_code": DEMO_TEST_OLD},
    }}
    current = {"nodes": {"model.demo.dim_item": {"name": "dim_item", "relation_name": '"memory"."ci"."dim_item"'}}}
    prod = {"nodes": {"model.demo.dim_item": {"name": "dim_item", "relation_name": '"memory"."prod"."dim_item"'}}}
    return T.build_test_diffs(
        run, test_uids=[uid], tests_manifest=tests_manifest, current=current, prod_baseline=prod,
        exists=exists, ci_catalog="memory", prod_catalogs=["memory"], row_limit=40,
        sql_diff_for=lambda _p: "--- a\n+++ b\n" + DEMO_TEST_DIFF,
    )


def build_demo_payload() -> dict:
    import duckdb

    con = duckdb.connect(":memory:")
    _seed(con)

    def run(sql):
        cur = con.execute(sql)
        names = [d[0] for d in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]

    def relation_for(m):
        prod = None if m == "mart_item_outlet" else ("prod", m)
        return prod, ("ci", m)

    edges = [{"from": a, "to": b} for a, b in EDGES]
    modified = {m for m, (_, edited) in MODELS.items() if edited}
    block = D.build_datadiff_payload(
        run, models=set(MODELS), edges=edges, modified=modified, relation_for=relation_for,
        key_for=lambda m: MODELS[m][0], dialect="duckdb", row_limit=40, column_edges=COLUMN_EDGES,
        round_decimals=4, key_source_for=lambda m: KEY_SOURCE[m],
        exclude_for=lambda m: {"loaded_at": "build time — changes on every run"} if m == "dim_item" else {},
        model_code={
            "dim_item": {"path": "models/marts/core/dim_item.sql", "sql_diff": DEMO_SQL_DIFF},
            "mart_item_outlet": {"path": "models/marts/core/mart_item_outlet.sql", "sql_diff": DEMO_NEW_FILE_DIFF},
            **{m: {"path": f"models/marts/{m}.sql", "sql": q} for m, q in DEMO_SQL.items()},
        },
    )

    apply_ai_results(block["models"], DEMO_AI)
    block["ai_summary"] = {"enabled": True, "model": "demo", "models_summarized": len(DEMO_AI)}

    payload = json.loads(FIXTURE.read_text())
    tmpl = payload["models"][0]
    payload["pr_number"] = "demo"
    payload["worktree"] = "vt-dbt-worktrees/feat-sneakers-split"
    payload["branch"] = "feat/sneakers-split"
    payload["commit_sha"] = "8c9d4e1"
    payload["models"] = []
    for name in MODELS:
        m = copy.deepcopy(tmpl)
        m.update({"name": name, "modified": name in modified, "column_changes": {"added": [], "removed": []},
                  "column_edges": COLUMN_EDGES.get(name, []), "contract_changes": {}, "build": {"status": "success"}})
        if name == "dim_item":
            m["path"], m["sql_diff"] = "models/marts/core/dim_item.sql", DEMO_SQL_DIFF
            m["column_changes"] = {"added": ["is_outlet"], "removed": []}
        if name == "mart_item_outlet":
            m["column_changes"] = {"added": [], "removed": [], "new_model": True}
        payload["models"].append(m)
    payload["modified"] = sorted(modified)
    payload["dag_models"] = sorted(MODELS)
    payload["impact_models"] = sorted(MODELS)
    payload["model_edges"] = edges
    payload["row_stats"] = [
        {"model": r["model"], "role": r["role"], "prod_rows": r["rows_prod"], "ci_rows": r["rows_ci"],
         "delta": None if r["rows_prod"] is None else r["rows_ci"] - r["rows_prod"],
         "prod_note": None, "ci_schema": "dbt_ci_demo", "prod_schema": "dbt_prod"}
        for r in block["models"]
    ]
    payload["datadiff"] = block

    def exists(cat, schema, table):
        return bool(run(f"select 1 from information_schema.tables where table_catalog = '{cat}' "
                        f"and table_schema = '{schema}' and table_name = '{table}'"))

    payload["test_diffs"] = _demo_test_diffs(run, exists)
    payload["modified_tests"] = [DEMO_TEST]
    payload["removed_tests"] = ["assert_old_stock_total"]
    payload["removed_models"] = [{"name": "fct_stock_legacy", "former_children": ["rpt_stock_legacy"]}]
    payload["pr_url"] = ""
    payload["primary_lineage_url"] = payload["lineage_subgraph_url"] = "about:blank"
    return payload


def make_handler(html: str | Path):
    static_body = html.encode() if isinstance(html, str) else None

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # every /ci/* route serves the SPA shell, like the SWA rewrite
            body = static_body if static_body is not None else html.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass

    return H


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


def serve(html: str, port: int = 0):
    """Start the demo server on a thread; returns (server, base_url)."""
    srv = _Server(("127.0.0.1", port), make_handler(html))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f"http://127.0.0.1:{srv.server_address[1]}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--out", type=Path, help="also write the rendered page here")
    ap.add_argument("--no-serve", action="store_true")
    ap.add_argument("--html", type=Path, help="serve this prebuilt page instead of the synthetic demo")
    args = ap.parse_args()
    if args.html:
        html_src: str | Path = args.html
        payload = {}
    else:
        payload = build_demo_payload()
        html_src = render_page(payload)
    if args.out:
        out_text = html_src.read_text() if isinstance(html_src, Path) else html_src
        args.out.write_text(out_text)
        (args.out.with_suffix(".json")).write_text(json.dumps(payload, indent=2, default=str))
        print(f"Wrote {args.out}")
    if args.no_serve:
        return 0
    srv, url = serve(html_src, args.port)
    print(f"{'Page' if args.html else 'Demo'}: {url}/ci/overview?pr=local   (Ctrl-C to stop)" if args.html
          else f"Demo: {url}/ci/diff?pr=demo   (Ctrl-C to stop)")
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        srv.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
