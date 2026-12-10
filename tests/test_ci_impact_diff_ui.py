"""Playwright check of the Data diff tab, driven by the real engine over a DuckDB demo."""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pw = pytest.importorskip("playwright.sync_api")

from ci_impact import datadiff as D  # noqa: E402
from ci_impact import demo  # noqa: E402
from ci_impact.render import render_page  # noqa: E402

SHOTS = Path(os.environ.get("CI_IMPACT_SHOTS", "target/ci-impact-demo"))


@pytest.fixture(scope="module")
def base_url():
    srv, url = demo.serve(render_page(demo.build_demo_payload()))
    yield url
    srv.shutdown()


@pytest.fixture()
def page(base_url):
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"no chromium for playwright: {exc}")
        ctx = browser.new_context(viewport={"width": 1280, "height": 900})
        pg = ctx.new_page()
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())  # mermaid CDN: offline
        pg.goto(f"{base_url}/ci/diff?pr=demo#dim_item")
        pg.wait_for_selector("[data-testid=diff-detail]")
        yield pg
        browser.close()


def shot(page, name):
    SHOTS.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(SHOTS / f"{name}.png"), full_page=True)
    except pw.Error:
        page.screenshot(path=str(SHOTS / f"{name}.png"))


def test_diff_tab_is_active_and_lists_changed_models_in_walk_order(page):
    assert page.locator("nav.tabs a[data-tab=diff]").get_attribute("class") == "active"
    names = page.locator("#diff-tree .sidenode:is(:has(.dot.changed), :has(.dot.new)) code").all_inner_texts()
    assert names == ["dim_item", "mart_item_outlet", "fct_sales_line", "agg_sales_daily_group"]
    shot(page, "01-diff-default")
    assert not page.errors, page.errors


def test_one_line_summary_matches_engine_numbers(page):
    s = demo.build_demo_payload()["datadiff"]["summary"]
    txt = page.locator("#diff-summary").inner_text().replace(",", "")
    assert f"{s['rows_changed']} rows changed" in txt and f"+{s['rows_added']}" in txt and f"−{s['rows_removed']}" in txt
    assert "4 of 8 models changed" in txt


def test_edited_model_shows_old_new_cells(page):
    detail = page.locator("[data-testid=diff-detail]")
    assert detail.get_attribute("data-model") == "dim_item"
    assert "Edited in this PR" in detail.inner_text()
    row = page.locator(".ddrow.changed").first
    assert "Schoenen" in row.locator(".ddold").first.inner_text()
    assert "Sneakers" in row.locator(".ddnew").first.inner_text()


def test_default_selection_is_the_model_with_most_differing_rows(base_url):
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page()
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
        pg.goto(f"{base_url}/ci/diff?pr=demo")
        pg.wait_for_selector("[data-testid=diff-detail]")
        assert pg.locator("[data-testid=diff-detail]").get_attribute("data-model") == "fct_sales_line"
        browser.close()


def test_changed_column_shows_value_transitions_with_counts(page):
    trans = page.locator("[data-testid=diff-transitions]").first.inner_text()
    assert "Schoenen" in trans and "Sneakers" in trans and "→" in trans


def test_overview_names_the_biggest_data_change(base_url):
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page()
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
        pg.goto(f"{base_url}/ci/overview?pr=demo")
        row = pg.locator("[data-testid=overview-results] tr", has_text="fct_sales_line")
        row.wait_for()
        assert "555 rows" in row.inner_text()
        browser.close()


def test_sampled_counts_are_scaled_and_marked_as_estimate():
    payload = demo.build_demo_payload()
    for m in payload["datadiff"]["models"]:
        if m["model"] == "dim_item":
            m["sampled"] = {"keep_one_in": 20}
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            pg = browser.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
            pg.wait_for_selector("[data-testid=diff-detail]")
            assert "≈2,060 changed" in pg.locator("[data-testid=diff-detail]").inner_text()  # 103 x 20
            assert "key sample" in pg.locator("[data-testid=diff-sampled]").inner_text()
            assert "estimate" in pg.locator("[data-testid=diff-sample-note]").inner_text()
            browser.close()
    finally:
        srv.shutdown()


def test_summary_includes_row_stats_metadata_and_new_model_kpis(page):
    page.click(".sidenode[data-open=dim_item]")
    meta = page.locator("[data-testid=diff-meta]").inner_text()
    assert "table" in meta and "schema" in meta
    page.click(".sidenode[data-open=mart_item_outlet]")
    assert "ci rows" in page.locator("#sec-summary").inner_text().lower()


def test_values_that_became_empty_are_called_out(page):
    cols = page.locator("[data-testid=diff-columns]").inner_text()
    assert "6 became empty" in cols  # items 200,400,…,1200 lose their price


def test_changed_column_names_the_parent_column_that_caused_it(page):
    page.click(".sidenode[data-open=fct_sales_line]")
    assert "← dim_item.artikelgroep_name" in page.locator("[data-testid=diff-columns]").inner_text()
    page.click(".sidenode[data-open=agg_sales_daily_group]")
    t = page.locator("[data-testid=diff-columns]").inner_text()
    assert "← fct_sales_line.amt_net" in t
    # artikelgroep_name is this model's key, and cnt_lines has no changed source column
    assert "dim_item" not in t
    shot(page, "06-why")


def test_key_and_its_source_are_shown(page):
    meta = page.locator("[data-testid=diff-meta]")
    assert "matched on item_no (primary key constraint)" in meta.inner_text()
    assert "rounded to 4 decimals" in meta.inner_text()
    page.click(".sidenode[data-open=agg_sales_daily_group]")
    assert "sale_date, artikelgroep_name (unique combination test)" in page.locator("[data-testid=diff-meta]").inner_text()


def test_identical_model_was_settled_by_the_hash_not_a_join():
    dd = demo.build_demo_payload()["datadiff"]
    feed = [m for m in dd["models"] if m["model"] == "exp_sales_feed"][0]
    assert feed["identical_by_hash"] is True and feed["status"] == "identical"


def test_build_time_columns_are_ignored_and_say_why(page):
    ign = page.locator("[data-testid=diff-ignored]").inner_text()
    assert "1 ignored: loaded_at" in ign and "build time" in ign
    assert "loaded_at" not in page.locator("[data-testid=diff-columns]").inner_text()
    heads = page.locator("[data-testid=diff-rows] thead th").all_inner_texts()
    assert "loaded_at" not in heads
    # the column differs on every row — ignoring it is what keeps 1,085 rows "same"
    assert "1,085 same" in page.locator("[data-testid=diff-detail]").inner_text()


def test_unchanged_columns_are_collapsed_to_one_line(page):
    cols = page.locator("[data-testid=diff-columns]").inner_text()
    assert "artikelgroep_name" in cols and "is_outlet" in cols and "new column" in cols
    assert "sku" not in cols
    unchanged = page.locator("[data-testid=diff-unchanged]")
    assert unchanged.locator("summary").inner_text() == "1 unchanged columns"
    assert not unchanged.evaluate("e => e.open") and "sku" in unchanged.text_content()


def test_inherited_model_explains_its_cause_and_jump_works(page):
    page.click(".sidenode[data-open=fct_sales_line]")
    detail = page.locator("[data-testid=diff-detail]")
    assert detail.get_attribute("data-model") == "fct_sales_line"
    assert "changed because of" in detail.inner_text()
    page.click(".ddjump[data-model=dim_item]")
    assert page.locator("[data-testid=diff-detail]").get_attribute("data-model") == "dim_item"
    assert page.url.endswith("#dim_item")


def test_rows_use_one_column_per_changed_field(page):
    page.click(".sidenode[data-open=fct_sales_line]")
    heads = page.locator("[data-testid=diff-rows] thead th").all_inner_texts()
    assert heads[:2] == ["line_id", "amt_net"] and "location_code" not in heads
    page.click(".sidenode[data-open=dim_item]")
    heads = page.locator("[data-testid=diff-rows] thead th").all_inner_texts()
    # the new column has no old value to diff: it gets a header, not cells
    assert heads == ["item_no", "artikelgroep_name", "unit_price", "is_outlet new column", "other columns"]
    shot(page, "02-inherited")


def test_column_click_filters_rows(page):
    page.click(".sidenode[data-open=dim_item]")
    page.click(".ddcolrow[data-col=artikelgroep_name]")
    assert page.locator(".ddcolrow.sel").count() == 1
    kinds = set(page.locator("[data-testid=diff-rows] tbody tr").evaluate_all("r => r.map(x => x.dataset.kind)"))
    assert kinds == {"changed"}
    shot(page, "03-column-filter")
    page.click("#dd-clear-col")
    assert page.locator(".ddrow.added").count() > 0


def test_kind_filter_and_key_search(page):
    page.click(".sidenode[data-open=dim_item]")
    page.uncheck("input[data-kind=changed]")
    kinds = set(page.locator("[data-testid=diff-rows] tbody tr").evaluate_all("r => r.map(x => x.dataset.kind)"))
    assert kinds == {"added", "removed"}
    page.check("input[data-kind=changed]")
    page.fill("#dd-search", "108")  # every 3rd shoe is renamed; item 108 is one
    keys = page.locator("[data-testid=diff-rows] tbody tr td:first-child").all_inner_texts()
    assert keys == ["108"]
    assert "Sneakers" in page.locator("[data-testid=diff-rows] tbody").inner_text()


def test_composite_key_new_model_and_quiet_group(page):
    page.click(".sidenode[data-open=agg_sales_daily_group]")
    assert "sale_date, artikelgroep_name" in page.locator("[data-testid=diff-rows] thead").inner_text()
    page.click(".sidenode[data-open=mart_item_outlet]")
    assert "New model" in page.locator("[data-testid=diff-detail]").inner_text()
    shot(page, "04-new-model")


def test_unchanged_models_are_listed_in_the_sidebar_with_their_reason(page):
    side = lambda m: page.locator(f".sidenode[data-open={m}]").inner_text()
    assert "identical" in side("exp_sales_feed")
    assert "not edited" in side("dim_location")
    assert all("parents identical" in side(m) for m in ("agg_stock_snapshot", "exp_feed_summary"))
    shot(page, "05-quiet-group")


def test_nav_has_three_tabs_and_columns_is_inside_data_diff(page):
    tabs = page.locator("nav.tabs a").evaluate_all("a => a.map(x => x.dataset.tab)")
    assert tabs == ["overview", "diff", "lineage"]
    assert page.locator("section#diff details#columns").count() == 1
    assert page.locator("details#stats").count() == 0
    assert page.locator("details#parity").count() == 0
    page.click("nav.tabs a[data-tab=lineage]")
    assert page.locator("section#lineage.active").count() == 1
    assert not page.errors, page.errors


def test_old_columns_url_opens_data_diff_for_model_with_field_changes(base_url):
    with pw.sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
        pg.goto(f"{base_url}/ci/columns?pr=demo#dim_item")
        assert pg.locator("nav.tabs a[data-tab=diff]").get_attribute("class") == "active"
        assert pg.locator("details#columns").get_attribute("open") is not None
        assert "Column lineage" in pg.locator("details#columns > summary").inner_text()
        assert pg.locator("details#columns").is_visible()
        b.close()


def test_column_lineage_only_shown_when_fields_changed(page):
    page.click(".sidenode[data-open=fct_sales_line]")
    assert page.locator("details#columns").is_hidden()
    assert page.locator('#secbar a[href="#columns"]').is_hidden()
    page.click(".sidenode[data-open=dim_item]")
    assert page.locator("details#columns").is_visible()
    txt = page.locator("#columns-root [data-model=dim_item]").inner_text()
    assert "added" in txt and "is_outlet" in txt
    rows = page.locator("#columns-root [data-model=dim_item] > details > table tbody tr").all_inner_texts()
    assert rows and all("unchanged" not in r for r in rows)  # only changed columns in the table
    assert not page.locator("#columns-root [data-model=dim_item] [data-testid=lineage-unchanged]").evaluate("e => e.open")


def test_disabled_block_shows_reason(base_url):
    payload = demo.build_demo_payload()
    payload["datadiff"] = {"enabled": False, "reason": "no pg dsn", "models": [], "skipped": []}
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo")
            assert "no pg dsn" in pg.locator("[data-testid=diff-disabled]").inner_text()
            b.close()
    finally:
        srv.shutdown()


def test_duplicate_key_warning_is_shown_and_model_stays_listed(base_url):
    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "exp_sales_feed"][0]
    m["dup_keys"] = {"prod": 3, "ci": 0}  # identical diff, but not trustworthy
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#exp_sales_feed")
            pg.wait_for_selector("[data-testid=diff-detail]")
            assert "not unique" in pg.locator("[data-testid=diff-dup]").inner_text()
            assert "did not" in pg.locator("[data-testid=diff-detail]").inner_text()
            assert "4 of 8 models changed" in pg.locator("#diff-summary").inner_text()
            assert "⚠" in pg.locator(".sidenode[data-open=exp_sales_feed]").inner_text()
            assert "not edited" in pg.locator(".sidenode[data-open=dim_location]").inner_text()
            pg.screenshot(path=str(SHOTS / "07-duplicate-key.png"), full_page=True)
            b.close()
    finally:
        srv.shutdown()


def test_model_without_a_key_explains_how_to_get_one(base_url):
    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "fct_sales_line"][0]
    m.update({"status": "no_key", "key": None, "key_source": None, "columns": [], "rows": [],
              "error": "No usable primary key"})
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#fct_sales_line")
            pg.wait_for_selector("[data-testid=diff-detail]")
            t = pg.locator("[data-testid=diff-nokey]").inner_text()
            assert "unique" in t and "pr_impact_pk" in t
            assert "6,000 → 5,940 rows" in pg.locator("[data-testid=diff-detail]").inner_text()
            assert "matched on" not in pg.locator("[data-testid=diff-meta]").inner_text()
            pg.screenshot(path=str(SHOTS / "08-no-key.png"), full_page=True)
            b.close()
    finally:
        srv.shutdown()


def test_model_matched_on_whole_rows_says_so(base_url):
    payload = demo.build_demo_payload()
    for x in payload["datadiff"]["models"]:
        x["sampled"] = None
    m = next(x for x in payload["datadiff"]["models"] if x["model"] == "fct_sales_line")
    m.update({"status": "changed", "matched_by": "row", "key": None, "key_source": None, "error": None,
              "rows": [], "rows_same": 5900, "rows_changed": 0, "rows_added": 40, "rows_removed": 0,
              "rows_prod_only": 100, "sampled": {"keep_one_in": 20},
              "columns": D._schema_only_columns(*({c["name"]: c[t] for c in m["columns"]} for t in ("type_ci", "type_prod")))})
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            errors = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#fct_sales_line")
            pg.wait_for_selector("[data-testid=diff-detail]")
            t = pg.locator("[data-testid=diff-rowmatch]").inner_text()
            assert "matched on all their values" in t and "pr_impact_pk" in t
            assert pg.locator("[data-testid=diff-nokey]").count() == 0
            assert "≈118,000 rows present on both sides" in pg.locator("[data-testid=diff-prod-only-model]").inner_text()
            assert "1-in-20 row sample" in pg.locator("[data-testid=diff-sampled]").inner_text()
            assert "row sample" in pg.locator("[data-testid=diff-sample-note]").inner_text()
            assert "matched on" not in pg.locator("[data-testid=diff-meta]").inner_text()
            assert "compared as part of whole rows" in pg.locator("[data-testid=diff-unchanged]").inner_text()
            assert "unchanged" not in pg.locator("#sec-summary").inner_text().lower()
            assert not errors, errors
            pg.screenshot(path=str(SHOTS / "08b-row-match.png"), full_page=True)
            b.close()
    finally:
        srv.shutdown()


def _fct_sales_line_page(base_url, **changes):
    payload = demo.build_demo_payload()
    for x in payload["datadiff"]["models"]:
        x["sampled"] = None
    m = next(x for x in payload["datadiff"]["models"] if x["model"] == "fct_sales_line")
    m.update({"rows": [], "rows_prod_only": 0, "sampled": None, **changes})
    return payload


def _warning_testids(payload):
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#fct_sales_line")
            pg.wait_for_selector("[data-testid=diff-detail]")
            ids = {t: pg.locator(f"[data-testid={t}]").count() for t in ("diff-declared-key", "diff-rowmatch")}
            text = pg.locator("[data-testid=diff-declared-key]").first.inner_text() if any(ids.values()) else ""
            b.close()
            return ids, text
    finally:
        srv.shutdown()


def test_declared_key_that_became_unusable_gets_its_own_warning(base_url):
    ids, text = _warning_testids(_fct_sales_line_page(
        base_url, status="changed", matched_by="row", key=None, declared_key="item_no", error=None))
    assert ids["diff-declared-key"] == 1 and ids["diff-rowmatch"] == 0
    assert "item_no" in text and "missing from the CI build" in text


def test_row_matched_kpi_counts_larger_side_not_the_sum(base_url):
    payload = _fct_sales_line_page(
        base_url, status="changed", matched_by="row", key=None, error=None, rows_prod=1000, rows_ci=1000,
        rows_same=0, rows_changed=0, rows_added=1000, rows_removed=1000)
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#fct_sales_line")
            pg.wait_for_selector("[data-testid=diff-detail]")
            kpi = pg.locator(".kpi", has_text="rows changed").inner_text()
            b.close()
    finally:
        srv.shutdown()
    assert "1,000" in kpi and "100.0%" in kpi and "2,000" not in kpi and "200.0%" not in kpi


def test_code_behind_the_diff_for_an_edited_model(page):
    code = page.locator("[data-testid=diff-code]")
    assert "models/marts/core/dim_item.sql" in code.inner_text()
    sql = page.locator("[data-testid=diff-code-sql]")
    assert sql.locator(".l-add").count() >= 5 and sql.locator(".l-del").count() >= 2
    assert sql.locator(".l-hunk").count() == 1
    t = sql.inner_text()
    assert "diff --git" not in t and "index 3f2a1b0" not in t and "+++ b/" not in t
    assert "when group_name = 'Schoenen' and item_no % 3 = 0 then 'Sneakers'" in t
    # the per-column view stays one click away when the diff already shows the code
    cols = page.locator("[data-testid=diff-code-cols]")
    assert not page.locator(".ddcol-code[data-col=unit_price]").is_visible()
    cols.locator("summary").click()
    assert "CASE WHEN item_no % 200 = 0 THEN NULL" in page.locator(".ddcol-code[data-col=unit_price]").inner_text()
    shot(page, "09-code-edited")


def test_code_behind_the_diff_for_an_inherited_model(page):
    page.click(".sidenode[data-open=fct_sales_line]")
    code = page.locator("[data-testid=diff-code]")
    assert "SQL did not change" in page.locator("[data-testid=diff-code-none]").inner_text()
    assert page.locator("[data-testid=diff-code-sql]").count() == 0
    t = code.locator(".ddcol-code[data-col=amt_net]").inner_text()
    assert "ROUND(p.amt_net * 1.05, 2)" in t and "dim_item.artikelgroep_name" in t
    page.click(".sidenode[data-open=agg_sales_daily_group]")
    t = page.locator("[data-testid=diff-code]").inner_text()
    assert "SUM(f.amt_net)" in t and "COUNT(*)" in t
    shot(page, "10-code-inherited")


def test_code_section_is_absent_when_nothing_is_known(base_url):
    payload = demo.build_demo_payload()
    for m in payload["datadiff"]["models"]:
        if m["model"] == "mart_item_outlet":
            m["code"] = {"path": None, "sql_diff": None, "sql_diff_truncated": False, "sql": None}
            for c in m["columns"]:
                c.pop("code", None)
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#mart_item_outlet")
            pg.wait_for_selector("[data-testid=diff-detail]")
            assert pg.locator("[data-testid=diff-code]").count() == 0
            b.close()
    finally:
        srv.shutdown()


def test_every_affected_model_shows_code(page):
    """The reviewer's question: no model that appears in the diff may come without its code."""
    names = page.locator("#diff-tree .sidenode:is(:has(.dot.changed), :has(.dot.new)) code").all_inner_texts()
    assert len(names) == 4
    for name in names:
        page.click(f".sidenode[data-open={name}]")
        code = page.locator("[data-testid=diff-code]")
        assert code.count() == 1, f"{name} has no code section"
        assert len(code.inner_text().strip()) > 40, name


def test_new_model_shows_its_file_and_no_comparison_line(page):
    page.click(".sidenode[data-open=mart_item_outlet]")
    d = page.locator("[data-testid=diff-detail]").inner_text()
    assert "matched on" not in d and "rounded" not in d  # nothing was compared
    sql = page.locator("[data-testid=diff-code-sql]")
    assert sql.locator(".l-add").count() == 6 and sql.locator(".l-del").count() == 0
    assert "models/marts/core/mart_item_outlet.sql" in page.locator("[data-testid=diff-code]").inner_text()
    assert "new file mode" not in sql.inner_text()
    shot(page, "11-new-model-code")


def test_model_without_column_code_falls_back_to_its_sql(base_url):
    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "fct_sales_line"][0]
    for c in m["columns"]:
        c.pop("code", None)  # e.g. SELECT * — lineage could not name the column
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#fct_sales_line")
            pg.wait_for_selector("[data-testid=diff-detail]")
            sql = pg.locator("[data-testid=diff-code-model]")
            assert sql.get_attribute("open") is not None  # nothing else to show → open
            assert "join {{ ref('dim_item') }} i using (item_no)" in sql.inner_text()
            pg.screenshot(path=str(SHOTS / "12-sql-fallback.png"), full_page=True)
            b.close()
    finally:
        srv.shutdown()


def test_column_profile_shows_net_effect_of_the_change(page):
    rows = [[td.inner_text() for td in tr.locator("td").all()] for tr in page.locator("[data-testid=diff-profile] tbody tr").all()]
    sums = [r for r in rows if r[0] == "sum"]
    # unit_price on the rows both sides have: prod → yours, with the change and its share.
    assert sums and sums[0][1:] == ["47,023", "46,903", "−119.7 (−0.3%)"]
    assert ["NULL", "0", "6"] == [r for r in rows if r[0] == "NULL"][0][:3]


def test_build_times_and_drift_warning_are_visible(page):
    assert "prod built 2026-10-01 00:00" in page.locator("[data-testid=diff-built]").inner_text()
    assert "newer source data" in page.locator("[data-testid=diff-drift]").inner_text()
    page.click(".sidenode[data-open=fct_sales_line]")
    assert "build time unknown" in page.locator("[data-testid=diff-built]").inner_text()
    assert page.locator("[data-testid=diff-drift]").count() == 0


def test_evidence_comes_before_code(page):
    order = page.evaluate("""() => ['diff-columns', 'diff-rows', 'diff-code'].map(
        t => document.querySelector('[data-testid=' + t + ']').getBoundingClientRect().top)""")
    assert order == sorted(order)


def test_clicking_a_transition_filters_the_rows(page):
    btn = page.locator(".ddtr").first
    before = page.locator("[data-testid=diff-rows] tbody tr").count()
    btn.click()
    assert page.locator("#dd-clear-col").inner_text().endswith("✕")
    rows = page.locator("[data-testid=diff-rows] tbody tr")
    assert 0 < rows.count() <= before
    page.click("#dd-clear-col")
    assert page.locator("[data-testid=diff-rows] tbody tr").count() == before


def test_overview_link_opens_the_diff_tab(base_url):
    with pw.sync_playwright() as p:
        browser = p.chromium.launch()
        pg = browser.new_page()
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
        pg.goto(f"{base_url}/ci/overview?pr=demo")
        pg.locator("[data-testid=overview-results] a[data-open=fct_sales_line]").click()
        pg.wait_for_selector("[data-testid=diff-detail]")
        assert pg.locator("nav.tabs a[data-tab=diff]").get_attribute("class") == "active"
        assert pg.locator("[data-testid=diff-detail]").get_attribute("data-model") == "fct_sales_line"
        browser.close()


def test_header_names_the_schemas_the_tables_were_found_in():
    payload = demo.build_demo_payload()
    payload["row_stats"] = [{"model": "a", "ci_schema": "dev_exports"}, {"model": "b", "ci_schema": "dev_intermediate"}]
    html = render_page(payload)
    assert "<code>dev_exports</code>, <code>dev_intermediate</code>" in html


def _cols_mode(page) -> list[str]:
    return [r.get_attribute("value") for r in page.locator("input[name=dd-cols]").all() if r.is_checked()]


def test_column_switch_modified_or_all(page):
    page.click(".sidenode[data-open=dim_item]")
    assert _cols_mode(page) == ["modified"]  # exactly one choice, modified by default
    heads = page.locator("[data-testid=diff-rows] thead th").all_inner_texts()
    assert "sku" not in heads and "is_outlet new column" in heads
    assert page.locator("th.ddsamecol").count() == 0
    page.check("input[name=dd-cols][value=all]")
    assert _cols_mode(page) == ["all"]
    heads_all = page.locator("[data-testid=diff-rows] thead th").all_inner_texts()
    assert "sku" in heads_all and "other columns" not in heads_all
    assert page.locator("th.ddsamecol").count() > 0
    page.check("input[name=dd-cols][value=modified]")
    assert page.locator("[data-testid=diff-rows] thead th").all_inner_texts() == heads


def test_modified_columns_are_not_capped():
    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "dim_item"][0]
    extra = [f"col_{i}" for i in range(8)]
    m["columns"] += [{"name": c, "status": "changed", "changed_rows": 1, "pct_same": 99.0} for c in extra]
    m["columns"].append({"name": "old_flag", "status": "removed", "changed_rows": None})
    for r in m["rows"]:
        if r["kind"] == "changed":
            r["cells"].update({c: {"old": 1, "new": 2} for c in extra})
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
            heads = pg.locator("[data-testid=diff-rows] thead th").all_inner_texts()
            assert all(c in heads for c in extra)  # more than 6 changed columns, all shown
            assert "old_flag dropped" in heads
            b.close()
    finally:
        srv.shutdown()


def test_show_all_columns_works_for_added_only_rows():
    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "dim_item"][0]
    m["rows_changed"] = 0
    m["rows_removed"] = 0
    m["rows_added"] = 1
    m["columns"] = [
        {"name": "item_no", "status": "key", "changed_rows": 0, "pct_same": 100.0},
        {"name": "target_area_code", "status": "same", "changed_rows": 0, "pct_same": 100.0},
        {"name": "buyer_group", "status": "same", "changed_rows": 0, "pct_same": 100.0},
    ]
    m["rows"] = [{
        "key": "ACST · None",
        "kind": "added",
        "cells": {
            "target_area_code": {"old": None, "new": "CC-GAL"},
            "buyer_group": {"old": None, "new": "BUYER"},
        },
    }]
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
            pg.check("input[name=dd-cols][value=all]")
            heads_default = pg.locator("[data-testid=diff-rows] thead th").all_inner_texts()
            assert heads_default == ["item_no", "target_area_code", "buyer_group"]
            row_cells = pg.locator("[data-testid=diff-rows] tbody tr.ddrow td").all_inner_texts()
            assert row_cells == ["ACST · None", "CC-GAL", "BUYER"]
            assert pg.locator("[data-testid=diff-rows] tbody tr.ddrow.added td").first.locator(".ddnew").count() == 1
            pg.check("input[name=dd-cols][value=modified]")
            assert pg.locator("[data-testid=diff-rows] thead th").all_inner_texts() == ["item_no", "other columns"]
            b.close()
    finally:
        srv.shutdown()


def test_middle_mouse_hold_scrolls_rows_table(page):
    page.set_viewport_size({"width": 450, "height": 700})
    page.click(".sidenode[data-open=fct_sales_line]")
    box_loc = page.locator(".dd-scroll.rows")
    box_loc.scroll_into_view_if_needed()
    assert box_loc.evaluate("el => el.scrollWidth > el.clientWidth")
    box = box_loc.bounding_box()
    assert box is not None
    page.mouse.move(box["x"] + 200, box["y"] + 80)
    page.mouse.down(button="middle")
    page.mouse.move(box["x"] + 80, box["y"] + 80)
    page.mouse.up(button="middle")
    assert box_loc.evaluate("el => el.scrollLeft") > 0


def test_columns_section_shows_single_and_composite_primary_key(page):
    page.click(".sidenode[data-open=dim_item]")
    txt = page.locator("[data-testid=diff-keys]").inner_text()
    assert "primary key:" in txt and "item_no" in txt
    assert "composite" not in txt

    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "dim_item"][0]
    m["key"] = "brand_code, merchandise_structure_code"
    m["key_source"] = "unique combination test"
    m["columns"] = [
        {"name": "brand_code", "status": "key", "changed_rows": 0, "pct_same": 100.0},
        {"name": "merchandise_structure_code", "status": "key", "changed_rows": 0, "pct_same": 100.0},
    ] + [c for c in m["columns"] if c["status"] != "key"]
    srv, url = demo.serve(render_page(payload))
    try:
        page.goto(f"{url}/ci/diff?pr=demo#dim_item")
        comp_txt = page.locator("[data-testid=diff-keys]").inner_text()
        assert "composite primary key:" in comp_txt
        assert "brand_code, merchandise_structure_code" in comp_txt
        assert "unique combination test" in comp_txt
    finally:
        srv.shutdown()


def test_search_finds_values_in_unchanged_columns_and_column_value_syntax(page):
    page.click(".sidenode[data-open=dim_item]")
    page.check("input[name=dd-cols][value=all]")
    same = page.locator("td.ddsamecol:not(.ddmute)").first.inner_text().strip()
    page.fill("#dd-search", same)
    assert page.locator("[data-testid=diff-rows] tbody tr.ddrow").count() >= 1
    col = page.locator("th.ddsamecol").first.inner_text().strip()
    page.fill("#dd-search", col + ":" + same)
    assert page.locator("[data-testid=diff-rows] tbody tr.ddrow").count() >= 1
    page.fill("#dd-search", col + ":zzz-no-such-value")
    assert page.locator("[data-testid=diff-rows] tbody tr.ddrow").count() == 0


def _lineage(page, base_url):
    page.goto(f"{base_url}/ci/lineage?pr=demo")
    page.wait_for_selector("[data-testid=lineage-graph] svg")


def test_lineage_colours_each_model_by_what_the_data_diff_found(page, base_url):
    _lineage(page, base_url)
    st = lambda m: page.locator(f".lin-node[data-model={m}]").get_attribute("data-status")
    assert st("dim_item") == "changed"
    assert st("mart_item_outlet") == "new"
    assert st("exp_sales_feed") == "identical"
    assert st("agg_stock_snapshot") == "skipped"  # parents identical: never compared
    assert "rows" in page.locator(".lin-node[data-model=dim_item] .lin-sub").text_content()
    assert not page.errors, page.errors


def test_lineage_has_no_docglow_embed(page, base_url):
    _lineage(page, base_url)
    assert page.locator("#lineage-docglow").count() == 0
    assert page.locator("#lineage-iframe").count() == 0


def test_clicking_a_lineage_node_opens_that_models_diff(page, base_url):
    _lineage(page, base_url)
    page.click(".lin-node[data-model=fct_sales_line]")
    page.wait_for_selector("nav.tabs a[data-tab=diff].active")
    assert "fct_sales_line" in page.locator(".sidenode.sel").inner_text()


def test_following_a_changed_column_highlights_the_models_that_read_it(page, base_url):
    _lineage(page, base_url)
    assert page.locator(".lin-node.hit").count() == 0
    group = page.locator("details.lin-group", has_text="dim_item")
    if group.count() and group.get_attribute("open") is None:
        group.locator("summary").click()
    page.click(".lin-pick[data-model=dim_item][data-col=artikelgroep_name]")
    hit = set(page.locator(".lin-node.hit").evaluate_all("n => n.map(x => x.dataset.model)"))
    assert {"fct_sales_line", "agg_sales_daily_group"} <= hit and "dim_location" not in hit
    assert "fct_sales_line.amt_net" in page.locator("[data-testid=lineage-reach]").inner_text()
    page.click(".lin-pick.on")
    assert page.locator(".lin-node.hit").count() == 0


TWO_HUNKS = "\n".join([
    "@@ -1,3 +1,3 @@",
    " select",
    "-    group_name as artikelgroep_name,",
    "+    upper(group_name) as artikelgroep_name,",
    " from stg",
    "@@ -40,3 +40,3 @@",
    " -- unrelated",
    "-    created_at as sort_stamp,",
    "+    updated_at as sort_stamp,",
    " from other",
])


def test_code_diff_shows_only_the_blocks_behind_changed_columns():
    payload = demo.build_demo_payload()
    for m in payload["datadiff"]["models"]:
        if m["model"] == "dim_item":
            m["code"]["sql_diff"] = TWO_HUNKS
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
            code = pg.locator("[data-testid=diff-code-sql]")
            assert "artikelgroep_name" in code.inner_text() and "sort_stamp" not in code.inner_text()
            assert "1 of 2 changed blocks" in pg.locator("[data-testid=diff-code-narrow]").inner_text()
            pg.check("#dd-fullcode")
            assert "sort_stamp" in pg.locator("[data-testid=diff-code-sql]").inner_text()
            b.close()
    finally:
        srv.shutdown()


def test_page_works_when_served_from_another_path():
    """The 8760 index serves the page as one file under /p/...: tabs and models must stay on that path."""
    srv, url = demo.serve(render_page(demo.build_demo_payload()))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/p/vt-dbt/impact-demo.html?pr=demo")
            pg.wait_for_selector("#overview-results table")
            pg.click(".sidenode[data-open=dim_item]")
            pg.wait_for_selector("[data-testid=diff-detail]")
            assert pg.url.split("?")[0].endswith("/p/vt-dbt/impact-demo.html"), pg.url
            assert pg.locator("section#diff.active").count() == 1
            pg.click("nav.tabs a[data-tab=lineage]")
            pg.wait_for_selector("[data-testid=lineage-graph] svg")
            assert "/p/vt-dbt/impact-demo.html" in pg.url and "tab=lineage" in pg.url, pg.url
            pg.goto(f"{url}/p/vt-dbt/impact-demo.html?pr=demo&tab=diff#fct_sales_line")
            pg.wait_for_selector("[data-testid=diff-detail]")
            assert pg.locator("[data-testid=diff-detail]").get_attribute("data-model") == "fct_sales_line"
            b.close()
    finally:
        srv.shutdown()


def test_ai_summary_and_column_explanations_render_and_escape_html(page):
    ai_box = page.locator("[data-testid=diff-ai-summary]")
    assert ai_box.count() == 1
    assert "ai-samenvatting" in ai_box.inner_text().lower()
    assert "Sneakers" in ai_box.locator("code").all_inner_texts()
    assert "`" not in ai_box.inner_text()

    col_ai = page.locator("[data-testid=diff-col-ai]")
    assert col_ai.count() == 3  # artikelgroep_name, unit_price, is_outlet
    assert any("CASE-expressie" in t for t in col_ai.all_inner_texts())
    assert "Sneakers" in col_ai.first.locator("code").all_inner_texts()


def test_ai_summary_escapes_untrusted_html_and_hides_when_absent():
    payload = demo.build_demo_payload()
    for m in payload["datadiff"]["models"]:
        if m["model"] == "dim_item":
            m["ai_summary"] = "Let op <img src=x onerror=alert(1)> in `customer_no`."
            m["ai_columns_summary"] = "Kolomoverzicht voor `dim_item`."
            m["ai_rows_summary"] = "Rijoverzicht voor `dim_item`."
            m["ai_code_summary"] = "Codeoverzicht voor `dim_item`."
            m["ai_lineage_summary"] = "Lineageoverzicht voor `dim_item`."
            m["columns"][1]["ai_explanation"] = "Veld <script>window.__xss=1</script> gewijzigd."
        elif m["model"] == "fct_sales_line":
            m.pop("ai_summary", None)
            for c in m["columns"]:
                c.pop("ai_explanation", None)
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
            pg.wait_for_selector("[data-testid=diff-ai-summary]")
            assert pg.locator("[data-testid=diff-ai-summary] img").count() == 0
            assert "<img" in pg.locator("[data-testid=diff-ai-summary]").inner_text()
            assert "Kolomoverzicht" in pg.locator("[data-testid=diff-columns-ai]").inner_text()
            assert "Rijoverzicht" in pg.locator("[data-testid=diff-rows-ai]").inner_text()
            assert "Codeoverzicht" in pg.locator("[data-testid=diff-code-ai]").inner_text()
            assert "Lineageoverzicht" in pg.locator("[data-testid=diff-lineage-ai]").inner_text()
            assert pg.evaluate("() => window.__xss || 0") == 0

            pg.click(".sidenode[data-open=fct_sales_line]")
            assert pg.locator("[data-testid=diff-ai-summary]").count() == 0
            assert pg.locator("[data-testid=diff-col-ai]").count() == 0
            b.close()
    finally:
        srv.shutdown()


def test_top_left_header_always_states_worktree_branch_and_commit(page):
    gs = page.locator("aside.side header [data-testid=git-state]")
    assert gs.is_visible()
    box = gs.bounding_box()
    assert box is not None and box["x"] < 290 and box["y"] < 220
    txt = gs.inner_text().lower()
    assert "worktree" in txt and "vt-dbt-worktrees/feat-sneakers-split" in txt
    assert "branch" in txt and "feat/sneakers-split" in txt
    assert "commit" in txt and "8c9d4e1" in txt


def test_transition_quotes_do_not_break_out_of_data_attributes():
    payload = demo.build_demo_payload()
    for m in payload["datadiff"]["models"]:
        if m["model"] == "dim_item":
            for c in m["columns"]:
                if c.get("transitions"):
                    c["transitions"][0]["old"] = 'a" onclick="window.__xss=1'
                    c["transitions"][0]["new"] = "b' onfocus='window.__xss=2"
                    break
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
            tr = pg.locator('button[data-old*="onclick"]').first
            tr.wait_for()
            assert tr.get_attribute("onclick") is None
            assert tr.get_attribute("data-old") == 'a" onclick="window.__xss=1'
            assert tr.get_attribute("data-new") == "b' onfocus='window.__xss=2"
            tr.click()
            assert pg.evaluate("() => window.__xss || 0") == 0
            b.close()
    finally:
        srv.shutdown()


def test_changed_test_has_its_own_page(page):
    assert page.locator("#test-tree-label").is_visible()
    page.click(".sidenode[data-open-test=assert_item_price_in_range]")
    detail = page.locator("[data-testid=test-detail]")
    assert detail.get_attribute("data-test") == "assert_item_price_in_range"
    assert "/ci/test" in page.url and page.url.endswith("#assert_item_price_in_range")
    kpis = page.locator("[data-testid=test-kpis] .val").all_inner_texts()
    assert kpis == ["30", "120", "141"]  # old on prod · new on prod · new on CI
    assert "+90 only new test" in page.locator("[data-testid=test-old-new-counts]").inner_text()
    assert page.locator("[data-testid=test-old-new-rows] tr.ddrow.added").count() > 0
    assert "only CI build" in page.locator("[data-testid=test-ci-prod-counts]").inner_text()
    assert page.locator("[data-testid=test-sql-diff] .l-add").count() == 1
    assert not page.errors
    shot(page, "10-test-page")
    page.click("[data-testid=test-meta] a[data-open=dim_item]")
    assert page.locator("[data-testid=diff-detail]").get_attribute("data-model") == "dim_item"
    assert page.locator("#test-tree .sidenode.sel").count() == 0


def test_test_page_from_overview_link_and_direct_url(base_url):
    with pw.sync_playwright() as p:
        b = p.chromium.launch()
        pg = b.new_page()
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
        pg.goto(f"{base_url}/ci/overview?pr=demo")
        pg.click("[data-testid=changed-tests] a[data-open-test]")
        assert pg.locator("section#test").is_visible()
        pg.goto(f"{base_url}/ci/test?pr=demo#assert_item_price_in_range")
        assert pg.locator("[data-testid=test-detail]").get_attribute("data-test") == "assert_item_price_in_range"
        b.close()


def test_test_page_without_result_diff_says_why():
    payload = demo.build_demo_payload()
    payload["test_diffs"] = {"enabled": False, "reason": "no compiled tests manifest (--tests-manifest)", "tests": []}
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/test?pr=demo#assert_item_price_in_range")
            assert "no compiled tests manifest" in pg.locator("[data-testid=test-unavailable]").inner_text()
            b.close()
    finally:
        srv.shutdown()


def _serve_and_open(payload, hash_):
    srv, url = demo.serve(render_page(payload))
    p = pw.sync_playwright().start()
    b = p.chromium.launch()
    pg = b.new_page()
    pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
    pg.goto(f"{url}/ci/test?pr=demo#{hash_}")
    return srv, p, b, pg


def test_test_page_columns_named_kind_and_values_and_incomparable_sides():
    payload = demo.build_demo_payload()
    t = payload["test_diffs"]["tests"][0]
    evil = 'x" onmouseover="window.__xss=1'
    t["prod"].update(columns=["kind", "values"], rows=[{"kind": evil, "values": 5}], failures=1, truncated=False)
    t["old"].update(columns=["kind", "values"], rows=[{"kind": evil, "values": 5}], failures=1, truncated=False)
    t["old_vs_new"] = {"same_columns": True, "identical": True, "only_a": 0, "only_b": 0, "both": 1, "rows": [],
                       "columns_a": ["kind", "values"], "columns_b": ["kind", "values"]}
    t["ci_vs_prod"] = {"same_columns": True, "identical": None, "only_a": None, "only_b": None, "both": None,
                       "rows": [], "columns_a": [], "columns_b": [], "note": "truncated, cannot be compared"}
    t["models"] = ["not_in_the_data_diff"]
    srv, p, b, pg = _serve_and_open(payload, t["name"])
    try:
        row = pg.locator("[data-testid=test-old-new-rows] tbody tr")
        assert row.count() == 1 and row.get_attribute("data-kind") is None
        assert evil in row.inner_text() and "5" in row.inner_text()
        assert pg.evaluate("() => window.__xss || 0") == 0
        sec = pg.locator("#test-ci-prod")
        assert "not comparable" in sec.inner_text() and "same result" not in sec.inner_text()
        assert pg.locator("[data-testid=test-meta] a[data-open]").count() == 0
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def test_test_page_without_changed_tests_says_so():
    payload = demo.build_demo_payload()
    payload["test_diffs"] = None
    payload["modified_tests"] = []
    srv, p, b, pg = _serve_and_open(payload, "")
    try:
        assert "no tests" in pg.locator("[data-testid=test-none]").inner_text()
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def test_overview_link_opens_the_right_page_when_two_tests_share_a_name():
    import copy

    payload = demo.build_demo_payload()
    base = payload["test_diffs"]["tests"][0]
    tests = []
    for model in ("m1", "m2"):
        t = copy.deepcopy(base)
        t.update(name="same", unique_id=f"unit_test.p.{model}.same", path=f"tests/{model}.yml")
        tests.append(t)
    payload["test_diffs"]["tests"] = tests
    payload["modified_tests"] = ["same", "same"]
    payload["removed_tests"] = []
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/overview?pr=demo")
            assert pg.locator("[data-testid=changed-tests] a[data-open-test]").count() == 1
            pg.click("[data-testid=changed-tests] a[data-open-test]")
            assert pg.locator("[data-testid=test-unavailable]").count() == 0
            assert "tests/m1.yml" in pg.locator("[data-testid=test-meta]").inner_text()
            assert pg.locator("#test-tree .sidenode").count() == 2
            pg.click("#test-tree .sidenode >> nth=1")
            assert "tests/m2.yml" in pg.locator("[data-testid=test-meta]").inner_text()
            assert pg.url.endswith("#unit_test.p.m2.same")
            b.close()
    finally:
        srv.shutdown()


def test_bare_name_hash_lands_on_the_first_test_with_that_name_not_on_the_first_test():
    import copy

    payload = demo.build_demo_payload()
    base = payload["test_diffs"]["tests"][0]
    tests = []
    for model, name in (("m0", "other"), ("m1", "same"), ("m2", "same")):
        t = copy.deepcopy(base)
        t.update(name=name, unique_id=f"unit_test.p.{model}.{name}", path=f"tests/{model}.yml")
        tests.append(t)
    payload["test_diffs"]["tests"] = tests
    payload["modified_tests"] = ["other", "same", "same"]
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/test?pr=demo#same")
            assert "tests/m1.yml" in pg.locator("[data-testid=test-meta]").inner_text()
            b.close()
    finally:
        srv.shutdown()


def test_hash_with_an_object_prototype_name_falls_back_to_the_first_test():
    payload = demo.build_demo_payload()
    first = payload["test_diffs"]["tests"][0]["name"]
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page()
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            for h in ("constructor", "__proto__"):
                pg.goto(f"{url}/ci/test?pr=demo#{h}")
                assert pg.locator("[data-testid=test-detail]").get_attribute("data-test") == first
            b.close()
    finally:
        srv.shutdown()


def _removals_page(payload):
    srv, url = demo.serve(render_page(payload))
    p = pw.sync_playwright().start()
    b = p.chromium.launch()
    pg = b.new_page()
    pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    return srv, p, b, pg, url, errors


def test_deleted_models_and_tests_are_listed_in_the_sidebar():
    payload = demo.build_demo_payload()
    payload["removed_models"] = [
        {"name": "fct_old", "former_children": ["int_old_reader"], "was_disabled": True},
        {"name": "dim_gone", "former_children": []},
        {"name": "dim_off", "former_children": [], "now_disabled": True},
    ]
    payload["removed_tests"] = ["relationships_fct_old_x"]
    srv, p, b, pg, url, errors = _removals_page(payload)
    try:
        pg.goto(f"{url}/ci/overview?pr=demo")
        gone = pg.locator("#diff-tree [data-removed]")
        assert gone.all_inner_texts() == [
            "fct_old\ndeleted · was already switched off", "dim_gone\ndeleted", "dim_off\nswitched off"]
        assert pg.locator("#diff-tree .side-group[data-group=removed] b").inner_text() == "3"
        removed_text = pg.locator("#removed-root").inner_text()
        assert "was already switched off" in removed_text
        assert "switched off" in pg.locator("#removed-root .change-block", has_text="dim_off").inner_text().lower()
        assert "removed" in pg.locator("#removed-root .change-block", has_text="dim_gone").inner_text().lower()
        assert pg.locator("#test-tree [data-removed-test=relationships_fct_old_x]").count() == 1
        # The changed demo test stays first and clickable; the deleted one is not a link.
        assert pg.locator("#test-tree a.sidenode").count() >= 1
        assert pg.locator("#test-tree a[data-removed-test]").count() == 0
        assert not errors
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def test_pr_that_only_deletes_tests_still_lists_them():
    payload = demo.build_demo_payload()
    payload["test_diffs"] = None
    payload["modified_tests"] = []
    payload["removed_tests"] = ["relationships_fct_old_x", "validate_old"]
    srv, p, b, pg, url, errors = _removals_page(payload)
    try:
        pg.goto(f"{url}/ci/test?pr=demo")
        assert pg.locator("#test-tree-label").is_visible()
        assert pg.locator("#test-tree [data-removed-test]").count() == 2
        assert "deletes 2" in pg.locator("[data-testid=test-none]").inner_text()
        assert not errors
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def test_added_column_with_row_values_keeps_its_new_column_label():
    payload = demo.build_demo_payload()
    m = [x for x in payload["datadiff"]["models"] if x["model"] == "dim_item"][0]
    m["rows_changed"] = m["rows_removed"] = 0
    m["rows_added"] = 1
    m["columns"] = [
        {"name": "item_no", "status": "key", "changed_rows": 0, "pct_same": 100.0},
        {"name": "buyer_group", "status": "added", "changed_rows": None},
    ]
    m["rows"] = [{"key": "ACST", "kind": "added", "cells": {"buyer_group": {"old": None, "new": "BUYER"}}}]
    srv, p, b, pg, url, errors = _removals_page(payload)
    try:
        pg.goto(f"{url}/ci/diff?pr=demo#dim_item")
        assert "new column" in pg.locator("[data-testid=diff-rows] thead th", has_text="buyer_group").inner_text()
        # Empty-state row spans exactly the table: key + one column in "modified" view.
        pg.fill("#dd-search", "zzz-no-match")
        td = pg.locator("[data-testid=diff-rows] tbody td.muted")
        assert int(td.get_attribute("colspan")) == pg.locator("[data-testid=diff-rows] thead th").count()
        assert not errors
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def test_pr_with_only_removals_does_not_claim_the_report_has_no_models():
    payload = demo.build_demo_payload()
    payload.update(modified=[], impact_models=[], dag_models=[], modified_tests=[], test_diffs=None)
    payload["datadiff"]["models"] = []
    payload["removed_models"] = [{"name": "fct_old", "former_children": []}]
    srv, p, b, pg, url, errors = _removals_page(payload)
    try:
        pg.goto(f"{url}/ci/overview?pr=demo")
        txt = pg.locator("#overview-results").inner_text()
        assert "No models changed or compared" in txt and "No models in this report" not in txt
        assert not errors
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def test_demo_payload_carries_removals_next_to_the_test_diff():
    payload = demo.build_demo_payload()
    assert payload["removed_models"] and payload["removed_tests"] and payload["test_diffs"]["tests"]


def test_overview_rows_differ_kpi_counts_larger_side_for_row_matched(base_url):
    payload = _fct_sales_line_page(
        base_url, status="changed", matched_by="row", key=None, error=None, rows_prod=1000, rows_ci=1000,
        rows_same=0, rows_changed=0, rows_added=1000, rows_removed=1000)
    for x in payload["datadiff"]["models"]:
        if x["model"] != "fct_sales_line":
            x.update(status="identical", rows_changed=0, rows_added=0, rows_removed=0)
    srv, url = demo.serve(render_page(payload))
    try:
        with pw.sync_playwright() as p:
            b = p.chromium.launch()
            pg = b.new_page(viewport={"width": 1280, "height": 900})
            pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
            pg.goto(f"{url}/ci/overview?pr=demo")
            pg.wait_for_selector("#overview-kpis .kpi")
            kpi = pg.locator("#overview-kpis .kpi", has_text="rows differ").inner_text()
            b.close()
    finally:
        srv.shutdown()
    assert "1,000" in kpi and "2,000" not in kpi


def test_sidebar_lists_parents_above_children_with_a_relation_line(page):
    rel = lambda m: page.locator(f".sidenode[data-open={m}] [data-testid=side-rel]").all_inner_texts()
    assert rel("dim_item") == ["parent"]
    assert rel("fct_sales_line") == ["child of dim_item"]
    assert rel("agg_sales_daily_group") == ["child of fct_sales_line"]
    depth = lambda m: page.locator(f".sidenode[data-open={m}]").get_attribute("data-depth")
    assert (depth("dim_item"), depth("fct_sales_line"), depth("agg_sales_daily_group")) == ("0", "1", "2")


def test_rows_panel_shows_the_new_columns_values_on_rows_both_sides_have(page):
    box = page.locator("[data-testid=diff-schema-rows]")
    assert box.count() == 1
    assert "new column" in box.locator("thead").inner_text()
    assert box.locator("tbody tr").count() > 0
    assert not page.errors, page.errors


def test_columns_section_explains_a_new_column_is_not_compared(page):
    note = page.locator("[data-testid=diff-col-schema-note]").first.inner_text()
    assert "nothing to compare" in note and "under Rows below" in note


def test_rows_changed_kpi_says_new_columns_are_not_counted(page):
    assert "not counted: 1 new column" in page.locator("[data-testid=diff-kpi-schema-note]").inner_text()


def test_overview_says_what_the_pr_does_per_edited_model(base_url):
    with pw.sync_playwright() as p:
        try:
            browser = p.chromium.launch()
        except Exception as exc:  # noqa: BLE001
            pytest.skip(f"no chromium for playwright: {exc}")
        pg = browser.new_page()
        pg.route("**/cdn.jsdelivr.net/**", lambda r: r.abort())
        pg.goto(f"{base_url}/ci/overview?pr=demo")
        items = pg.locator("[data-testid=pr-does] li").all_inner_texts()
        assert any(t.startswith("dim_item") and "is_outlet" in t for t in items)
        assert "Downstream:" in pg.locator("[data-testid=pr-does-downstream]").inner_text()
        browser.close()


def _visit(payload, path, fn):
    """Render ``payload``, open ``path`` and call ``fn(page)``; returns what ``fn`` returns."""
    srv, p, b, pg, url, errors = _removals_page(payload)
    try:
        pg.goto(f"{url}{path}")
        pg.wait_for_selector("nav.tabs")
        out = fn(pg)
        assert not errors, errors
        return out
    finally:
        b.close()
        p.stop()
        srv.shutdown()


def _noise_payload(partial=True):
    """dim_item only adds a column (rows untouched): everything below it differs without the PR."""
    payload = demo.build_demo_payload()
    for m in payload["datadiff"]["models"]:
        if m["model"] == "dim_item":
            m.update(rows_changed=0, rows_added=0, rows_removed=0, rows_prod_only=5 if partial else 0)
            m["columns"] = [c for c in m["columns"] if c["status"] in ("key", "added")]
            m["rows"] = []
    payload["datadiff"]["ci_partial"] = partial
    return payload


def test_noise_is_kept_out_of_totals_and_never_opens_first():
    def look(pg):
        pg.wait_for_selector("[data-testid=diff-detail]")
        return (pg.locator("[data-testid=diff-noise-note]").count(), pg.locator("[data-testid=diff-detail]").get_attribute("data-model"),
                pg.locator("#diff-summary").inner_text())
    noise, opened, summary = _visit(_noise_payload(), "/ci/diff?pr=demo", look)
    assert noise == 1 and opened not in ("fct_sales_line", "agg_sales_daily_group")
    assert "0 rows changed" in summary


def test_not_pr_note_is_a_class_not_inline_style():
    def look(pg):
        el = pg.locator("[data-testid=diff-not-pr]").first
        el.wait_for(state="attached")
        return el.get_attribute("style"), el.get_attribute("class")
    style, cls = _visit(_noise_payload(), "/ci/diff?pr=demo#fct_sales_line", look)
    assert style is None and "dd-notpr" in cls


def test_overview_noise_kpi_names_partial_data_only_for_a_partial_build():
    kpi = lambda pg: pg.locator("#overview-kpis .kpi", has_text="models changed").inner_text().lower()
    assert "partial ci data" in _visit(_noise_payload(True), "/ci/overview?pr=demo", kpi)
    full = _visit(_noise_payload(False), "/ci/overview?pr=demo", kpi)
    assert "partial" not in full and "not from this pr" in full


def test_text_values_are_shown_as_they_are():
    payload = demo.build_demo_payload()
    dim = [m for m in payload["datadiff"]["models"] if m["model"] == "dim_item"][0]
    col = [c for c in dim["columns"] if c["name"] == "artikelgroep_name"][0]
    col["transitions"] = [{"old": "00123", "new": "2024", "rows": 3}]
    txt = _visit(payload, "/ci/diff?pr=demo#dim_item", lambda pg: pg.locator("[data-col=artikelgroep_name][data-old]").first.inner_text())
    assert "00123" in txt and "2024" in txt and "2,024" not in txt


def test_numeric_column_values_are_formatted_and_text_column_values_are_not():
    payload = demo.build_demo_payload()
    dim = [m for m in payload["datadiff"]["models"] if m["model"] == "dim_item"][0]
    cols = {c["name"]: c for c in dim["columns"]}
    cols["unit_price"]["transitions"] = [{"old": "12345.6700", "new": "12345.8800", "rows": 3}]
    cols["artikelgroep_name"]["transitions"] = [{"old": "00123", "new": "12345.6700", "rows": 3}]
    txt = lambda col: _visit(payload, "/ci/diff?pr=demo#dim_item",
                             lambda pg: pg.locator(f"[data-col={col}][data-old]").first.inner_text())
    assert "12,345.6700" in txt("unit_price") and "12,345.8800" in txt("unit_price")
    assert "00123" in txt("artikelgroep_name") and "12345.6700" in txt("artikelgroep_name")
    cols["unit_price"]["transitions"] = [{"old": "0.0010", "new": "12345678901234567890", "rows": 1}]
    shown = txt("unit_price")
    assert "0.0010" in shown and "12,345,678,901,234,567,890" in shown


def _yaml_for(values, profile):
    payload = demo.build_demo_payload()
    dim = [m for m in payload["datadiff"]["models"] if m["model"] == "dim_item"][0]
    col = [c for c in dim["columns"] if c["name"] == "is_outlet"][0]
    col["values"] = values
    col["profile"] = {"prod": None, "ci": profile}
    payload["untested_new_columns"] = [{"model": "dim_item", "columns": ["is_outlet"]}]

    def look(pg):
        pg.evaluate("document.getElementById('tests-card').open = true")
        pg.wait_for_selector("[data-testid=untested-yaml]")
        return pg.locator("[data-testid=untested-yaml] pre").first.inner_text()
    return _visit(payload, "/ci/overview?pr=demo", look)


def test_suggested_yaml_only_proposes_checks_the_report_proves():
    top5 = [{"value": v, "rows": 1} for v in "abcde"]
    unproven = _yaml_for(top5, {"kind": "text", "n": 9, "distinct": 8, "nulls": 2})
    assert "- not_null" not in unproven and "- accepted_values" not in unproven
    assert "# check: not_null" in unproven and "# check: accepted_values" in unproven
    assert "data_tests: []" in unproven
    proven = _yaml_for(top5, {"kind": "text", "n": 9, "distinct": 5, "nulls": 0})
    assert "- not_null" in proven and "values: ['a', 'b', 'c', 'd', 'e']" in proven and "check" not in proven


def test_not_run_checks_are_listed_above_passed_ones():
    payload = demo.build_demo_payload()
    payload["tests"] = {"total": 3, "have_status": True, "passed": 2, "failed": 0, "not_run": 1, "tests": [
        {"name": "t_pass", "models": ["dim_item"], "status": "pass", "bucket": "passed"},
        {"name": "t_other_pass", "models": ["dim_item"], "status": "pass", "bucket": "passed"},
        {"name": "t_never", "models": ["dim_item"], "status": None, "bucket": "not_run"}]}
    def look(pg):
        pg.evaluate("document.getElementById('tests-card').open = true")
        return pg.locator("#tests-root tbody tr td:first-child").all_inner_texts()
    assert _visit(payload, "/ci/overview?pr=demo", look)[0] == "t_never"


def test_ci_window_text_says_the_end_day_is_not_included():
    payload = demo.build_demo_payload()
    payload["ci_sample"] = {"start": "2026-11-01", "end": "2026-12-01"}
    txt = _visit(payload, "/ci/overview?pr=demo", lambda pg: pg.locator("[data-testid=ci-window]").inner_text())
    assert "from 2026-11-01 up to, not including, 2026-12-01" in txt


def test_schema_sample_hides_while_a_column_filter_is_on():
    def look(pg):
        pg.wait_for_selector("[data-testid=diff-schema-rows]")
        pg.click(".ddcolrow[data-col=artikelgroep_name]")
        return pg.locator("[data-testid=diff-schema-rows]").count()
    assert _visit(demo.build_demo_payload(), "/ci/diff?pr=demo#dim_item", look) == 0


def test_suggested_yaml_quotes_every_value_and_appears_once():
    payload = demo.build_demo_payload()
    dim = [m for m in payload["datadiff"]["models"] if m["model"] == "dim_item"][0]
    outlet = [c for c in dim["columns"] if c["name"] == "is_outlet"][0]
    outlet["values"] = [{"value": "O'Brien", "rows": 2}, {"value": "00", "rows": 1}]
    outlet["profile"] = {"prod": None, "ci": {"kind": "text", "n": 3, "distinct": 2, "nulls": 0}}
    payload["untested_new_columns"] = [{"model": "dim_item", "columns": ["is_outlet"]}]

    def look(pg):
        pg.evaluate("document.getElementById('tests-card').open = true")
        pg.wait_for_selector("[data-testid=untested-yaml]")
        return pg.locator("[data-testid=untested-yaml]").count(), pg.locator("[data-testid=untested-yaml] pre").first.inner_text()
    n, yml = _visit(payload, "/ci/overview?pr=demo", look)
    assert n == 1 and "values: ['O''Brien', '00']" in yml


def test_overview_names_a_type_change_when_no_row_changed():
    payload = demo.build_demo_payload()
    dim = [m for m in payload["datadiff"]["models"] if m["model"] == "dim_item"][0]
    dim.update(rows_changed=0, rows_added=0, rows_removed=0)
    dim["columns"] = [{"name": "item_no", "status": "key", "changed_rows": 0},
                      {"name": "amt", "status": "changed", "changed_rows": 0, "type_prod": "numeric", "type_ci": "bigint"}]
    items = _visit(payload, "/ci/overview?pr=demo", lambda pg: pg.locator("[data-testid=pr-does] li").all_inner_texts())
    line = [t for t in items if t.startswith("dim_item")][0]
    assert "type changed on amt" in line and "every other column equal" not in line


def test_sidebar_relation_gives_each_parent_its_own_distance():
    payload = demo.build_demo_payload()
    payload["model_edges"] += [{"from": "mart_item_outlet", "to": "int_bridge"},
                               {"from": "int_bridge", "to": "agg_sales_daily_group"}]
    rel = _visit(payload, "/ci/overview?pr=demo", lambda pg: pg.locator(
        ".sidenode[data-open=agg_sales_daily_group] [data-testid=side-rel]").all_inner_texts())
    assert rel == ["child of mart_item_outlet (via 1 model), fct_sales_line"]
