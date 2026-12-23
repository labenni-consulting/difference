"""The data diff comment: what is the PR's own, and what may never leave the login."""
from __future__ import annotations

import json
import sys

import pytest

from ci_impact import datadiff_comment as C
from ci_impact.manifest import project_pii

ALLOW = {"comment_allowed_columns": ["*customer_no"]}


def _model(name, status="changed", **kw):
    return {"model": name, "status": status, "rows_same": 90, "rows_changed": 10, "rows_added": 0, "rows_removed": 0,
            "columns": [], "origin": "own", **kw}


def _col(name, old="OLD", new="NEW", rows=10):
    return {"name": name, "status": "changed", "changed_rows": rows,
            "transitions": [{"old": old, "new": new, "rows": rows}]}


def _payload(models, *, modified=("fct_a",), edges=(), **kw):
    return {
        "commit_sha": "abc123", "modified": list(modified), "pii": {"columns": ["customer_no", "secret_tag"], "models": ["pii_model"]},
        "models": [{"name": m, "path": f"models/{m}.sql"} for m in modified],
        "model_edges": [{"from": a, "to": b} for a, b in edges],
        "datadiff": {"enabled": True, "ci_partial": True, "models": models, "skipped": []}, **kw,
    }


def _md(payload, files=("models/fct_a.sql",), cfg=ALLOW, **kw):
    return C.build_comment(payload, changed_files=set(files), cfg=cfg, **kw)


def test_own_table_shows_counts_and_values():
    md = _md(_payload([_model("fct_a", columns=[_col("status_code", None, "N/A")], sampled={"keep_one_in": 20})]),
             page_url="https://x/ci/diff?pr=1")
    assert "**Deze PR wijzigt 1 model:** 1 met verschil, 0 gelijk, 0 niet vergeleken." in md
    assert "| `fct_a` | 10 van 100 (10%) ¹ | 0 | `status_code` (10) |" in md
    assert "| `status_code` | _leeg_ → `N/A` | 10 van 10 |" in md
    assert "1 op de 20" in md and "https://x/ci/diff?pr=1" in md


@pytest.mark.parametrize("column", [
    "secret_tag", "Secret_Tag", "secretTag", "last_name", "lastname", "customer_email", "ship_to_post_code",
    "phone_no_2", "First Name", "firstName", "Bill-to Name 2", "sell_to_name", "ship_to_name", "search_name",
    "name_2", "Name 2", "full_name", "customer_name", "Sell-to Customer Name", "social_media_1", "telephone",
    "birthdate", "dob", "bsn", "infix", "personnel_number", "emailaddress", "E-Mail", "ACAWearer Name",
    "Account Holder Name", "manager_name", "department_manager_names", "comment", "note", "remarks"])
def test_personal_data_is_hidden_by_tag_and_by_name(column):
    added = {"name": f"{column}", "status": "added", "values": [{"value": "SECRET", "rows": 1}]}
    for col in (_col(column, "SECRET", "SECRET"), added):
        md = _md(_payload([_model("fct_a", columns=[col])]))
        assert "SECRET" not in md
        assert f"`{column}` | _verborgen_" in md


@pytest.mark.parametrize("column", [
    "location_name_2", "credit_note_no", "show_comment_flag", "county", "user_id", "user_name", "salesperson_code",
    "purchasing_name", "brand_name", "winner_name", "name", "transfer_to_name", "pay_to_name"])
def test_business_columns_stay_visible(column):
    assert "`NEW`" in _md(_payload([_model("fct_a", columns=[_col(column)])]))


def test_duplicate_keys_are_never_reported_as_equal():
    md = _md(_payload([_model("fct_a", "identical", rows_same=0, rows_changed=0, dup_keys={"prod": 0, "ci": 100})]))
    assert "1 met verschil, 0 gelijk" in md and "Gelijk aan prod" not in md
    assert "dubbele sleutels: prod 0, deze PR 100 ⁴" in md and "⁴ Sleutels" in md


@pytest.mark.parametrize("grown, known", [(0, True), (1, False), (None, False)])
def test_duplicate_keys_prod_has_too_are_no_difference(grown, known):
    dup = {"rows_changed": 0, "dup_keys": {"prod": 3, "ci": 3}, "dup_keys_grown": grown, "sampled": {"keep_one_in": 20}}
    p = _payload([_model("fct_a", "identical", **dup), _model("stale", "identical", **dup)], modified=("fct_a", "stale"))
    md = _md(p)
    assert ("0 met verschil, 0 gelijk, 0 niet vergeleken, 1 gelijk op unieke sleutels." in md) is known
    assert ("niet vergeleken (2):** `fct_a` ¹, `stale` ¹" in md) is known
    assert "¹ Steekproef: 1 op de 20 sleutels." in md
    assert ("vergelijkingsbasis" not in md) is known
    assert "Gelijk aan prod" not in md


def test_removed_models_are_split_on_the_changed_files():
    removed = [{"name": "mine", "path": "models/mine.sql"}, {"name": "theirs", "path": "models/theirs.sql"},
               {"name": "old_engine"}, {"name": "off", "path": "models/off.sql", "now_disabled": True}]
    p = _payload([_model("fct_a")], removed_models=removed)
    for payload in (p, p | {"datadiff": {"enabled": False}}):
        md = _md(payload, files=("dbt/models/fct_a.sql", "dbt/models/mine.sql"))
        assert "**Verwijderd of uitgezet:** `mine`, `off`, `old_engine`\n" in md
        assert "niet in deze PR (de vergelijkingsbasis kent ze nog): `theirs`\n" in md


def test_project_in_a_subfolder_still_matches_the_changed_files():
    md = _md(_payload([_model("fct_a")]), files=("dbt/models/fct_a.sql",))
    assert "Deze PR wijzigt 1 model" in md and "vergelijkingsbasis" not in md
    assert "Deze PR wijzigt zelf geen" in _md(_payload([_model("fct_a")]), files=("xmodels/fct_a.sql",))


def test_only_a_stale_model_that_differs_is_warned_about():
    # "stale" is equal on a hash sample without a key: triage counts that as a possible change, the comment does not.
    stale = [_model("stale", "identical", rows_changed=0, matched_by="row", sampled={"keep_one_in": 20}),
             _model("gone", "error", error="x")]
    child = _model("below", origin="inherited", inherited_from=["fct_a"])
    p = _payload([_model("fct_a"), *stale, child], modified=("fct_a", "stale", "gone"),
                 edges=[("fct_a", "below"), ("stale", "below"), ("gone", "below")])
    md = _md(p)
    assert "vergelijkingsbasis" not in md and "<b>Doorwerking: 1 tabel</b>" in md


def test_stale_model_with_only_a_new_column_stays_outside_the_pr():
    stale = _model("stale", rows_changed=0, columns=[{"name": "n", "status": "added"}])
    p = _payload([_model("fct_a"), stale], modified=("fct_a", "stale"), edges=[("fct_a", "stale")])
    g = C.group_models(p, {"fct_a"}, {"stale"})
    assert [m["model"] for m in g["other"]] == ["stale"]


def test_sampled_equal_table_is_marked():
    md = _md(_payload([_model("fct_a", "identical", rows_changed=0, sampled={"keep_one_in": 20})]))
    assert "`fct_a` ¹" in md and "1 op de 20" in md


def test_no_key_compares_only_counts():
    same = _model("fct_a", "no_key", rows_same=0, rows_changed=0)
    md = _md(_payload([same]))
    assert "0 met verschil, 0 gelijk, 0 niet vergeleken, 1 alleen op rijaantal vergeleken." in md
    assert "geen extra rijen in de PR (1):** `fct_a`" in md and "²" not in md
    full = _payload([same])
    full["datadiff"]["ci_partial"] = False
    assert "aantallen gelijk (1):** `fct_a`" in _md(full)
    more = _md(_payload([same | {"rows_added": 3}]))
    assert "1 met verschil" in more and "| `fct_a` | — ³ | 3 |" in more
    assert "³ Geen bruikbare sleutel: alleen rijaantallen vergeleken." in more and "²" not in more
    by_row = _md(_payload([_model("fct_a", matched_by="row")]))
    assert "| `fct_a` | — ² |" in by_row and "³" not in by_row


def test_sampled_build_is_said_without_the_datadiff_flag():
    p = _payload([_model("fct_a", rows_removed=7)], ci_sample={"start": "2026-01-02", "end": "2026-02-03"})
    p["datadiff"]["ci_partial"] = False
    md = _md(p)
    assert "maar een deel van de data van 02-01 t/m 03-02" in md and "Rijen weg" not in md


def test_almost_all_rows_changed_is_not_100_percent():
    assert "9.996 van 10.000 (>99%)" in _md(_payload([_model("fct_a", rows_same=4, rows_changed=9996)]))
    assert "(100%)" in _md(_payload([_model("fct_a", rows_same=0)]))


@pytest.mark.parametrize("max_chars", [300, 500, 3000])
def test_cut_comment_keeps_its_folds_closed(max_chars):
    cols = [_col("c", "v" * 40, "w" * 40)]
    p = _payload([_model("fct_a", columns=cols)] + [_model(f"same_{i:04d}", "identical") for i in range(2500)])
    md = _md(p, max_chars=max_chars)
    assert len(md) <= max_chars and md.count("<details>") == md.count("</details>")
    if max_chars == 3000:
        assert "en 2475 meer" in md and "Ingekort" not in md
    else:
        assert "Ingekort" in md


def test_hard_cut_closes_an_open_fold():
    text = "kop\n<details><summary>x</summary>\n\n" + "regel\n" * 100 + "</details>\n"
    cut = C._hard_cut(text, 200)
    assert len(cut) <= 200 and cut.count("<details>") == cut.count("</details>") == 1 and "Ingekort" in cut


def test_project_pii_unites_the_manifests():
    def manifest(name, column):
        return {"nodes": {f"model.p.{name}": {"resource_type": "model", "name": name, "config": {"meta": {"pii": True}},
                                              "columns": {column: {"meta": {"pii": True}}}}}}
    assert project_pii(manifest("a", "x"), manifest("b", "y")) == {"columns": ["x", "y"], "models": ["a", "b"]}


def test_allowed_column_is_shown_although_tagged():
    p = _payload([_model("fct_a", columns=[_col("customer_no", "301", "302")])])
    assert "`301` → `302`" in _md(p)
    assert "`301`" not in _md(p, cfg={})
    for raw in ("customer_no_", "Customer No_"):
        assert "`301`" in _md(_payload([_model("fct_a", columns=[_col(raw, "301", "302")])]))


def test_no_values_without_a_pii_list():
    p = _payload([_model("fct_a", columns=[_col("customer_no", "301"), _col("status_code", "SECRET")])])
    del p["pii"]
    md = _md(p)
    assert "SECRET" not in md and "301" not in md
    assert "10 van 100" in md


def test_model_marked_pii_shows_no_values_even_for_an_allowed_column():
    p = _payload([_model("pii_model", columns=[_col("customer_no", "301"), _col("status_code", "SECRET")])],
                 modified=("pii_model",))
    md = _md(p, files=("models/pii_model.sql",))
    assert "SECRET" not in md and "301" not in md


def test_sample_rows_and_errors_never_reach_the_comment():
    md = _md(_payload([
        _model("fct_a", rows=[{"key": "SECRET", "cells": {"x": "SECRET"}}], schema_rows=[{"key": "SECRET"}]),
        _model("fct_b", "error", error="SECRET (Key)=(42)", origin="inherited"),
        _model("fct_c", "error", error="no built table found SECRET", origin="inherited"),
    ]))
    assert "SECRET" not in md
    assert "**Vergelijking mislukt (1):** `fct_b`" in md
    assert "**Niet gebouwd in de CI (1):** `fct_c`" in md


def _new(key, **cells):
    return {"key": key, "kind": "added", "cells": {c: {"old": None, "new": v} for c, v in cells.items()}}


def _chg(key, **cells):
    return {"key": key, "kind": "changed", "cells": {c: {"old": o, "new": n} for c, (o, n) in cells.items()}}


def _amount(name, old, new, *, rows, changed, kind="number"):
    side = lambda v: {"kind": kind, "sm": v}  # noqa: E731
    return {"name": name, "status": "changed", "changed_rows": changed, "profile": {"prod": side(old), "ci": side(new)},
            "transitions": [{"old": "2.00", "new": "1.00", "rows": rows}, {"old": "9", "new": "8", "rows": 1}]}


@pytest.mark.parametrize("rows, cell", [
    (50, "`2.00` → `1.00` | 50 van 100 |"),
    (49, "`2.00` → `1.00`<br>totaal 2.000.000 → 1.900.000 (−5,0%) ⁵ | 49 van 100 |"),
    (5, "`2.00` → `1.00`<br>totaal 2.000.000 → 1.900.000 (−5,0%) ⁵ | 5 van 100 |"),
    (4, "veel verschillende waarden, totaal 2.000.000 → 1.900.000 (−5,0%) ⁵ | 100 |")])
def test_total_when_no_change_speaks_for_the_column(rows, cell):
    md = _md(_payload([_model("fct_a", columns=[_amount("amt", 2000000.4, 1900000.2, rows=rows, changed=100)])]))
    assert f"| `amt` | {cell}" in md
    assert ("⁵ Totaal van alle vergeleken rijen" in md) is (rows < 50)


@pytest.mark.parametrize("old, new, text", [
    (402.5, 410.0, "totaal 402,50 → 410 (+1,9%)"), (-100, -150, "totaal -100 → -150 (−50%)"), (0, 5, "totaal 0 → 5 ⁵"),
    (7, 7.001, "totaal blijft 7 ⁵"), (1e6, 1e6 + 1, "totaal 1.000.000 → 1.000.001 (<0,1%)")])
def test_total_is_written_in_dutch(old, new, text):
    assert text in _md(_payload([_model("fct_a", columns=[_amount("amt", old, new, rows=1, changed=100)])]))


@pytest.mark.parametrize("column", ["line_type_id", "document_no", "iso_week", "date_key", "unit_price"])
def test_codes_and_moments_are_not_added_up(column):
    md = _md(_payload([_model("fct_a", columns=[_amount(column, 10, 20, rows=1, changed=100)])]))
    assert "totaal" not in md and "`2.00` → `1.00` | 1 van 100 |" in md


def test_total_of_personal_data_is_hidden():
    md = _md(_payload([_model("fct_a", columns=[_amount("secret_tag", 10, 20, rows=1, changed=100)])]))
    assert "totaal" not in md and "⁵" not in md and "| `secret_tag` | _verborgen_ | |" in md.replace("|  |", "| |")


def test_example_rows_show_which_changes_belong_together():
    rows = [*[_chg(f"CM · {i}", amt=("1", "2")) for i in range(6)], _chg("CM · 80", kind=(True, False)),
            _chg("CM · 90", amt=("0", "3"), kind=(2, 5)), *[_new(f"None · {i}", amt="7", kind=1) for i in range(3)]]
    md = _md(_payload([_model("fct_a", key="source, line_no", rows_changed=8, rows_added=3, rows=rows,
                              columns=[_col("amt"), _col("kind", rows=2)])]))
    assert "**Voorbeeldrijen** (3 van 8 gewijzigd, 2 van 3 nieuw ➕; · = gelijk)" in md
    table = md[md.index("| `source` · `line_no` |"):].splitlines()[:7]
    assert table == ["| `source` · `line_no` | `amt` | `kind` |", "|---|---|---|", "| `CM` · `0` | `1` → `2` | · |",
                     "| `CM` · `80` | · | `true` → `false` |", "| `CM` · `90` | `0` → `3` | `2` → `5` |",
                     "| ➕ _leeg_ · `0` | `7` | `1` |", "| ➕ _leeg_ · `1` | `7` | `1` |"]


def test_only_new_or_dropped_rows_show_their_own_columns():
    gone = {"key": "8", "kind": "removed", "cells": {"amt": {"old": "5", "new": None}, "last_name": {"old": "SECRET", "new": None}}}
    md = _md(_payload([_model("fct_a", key="id", rows_changed=0, rows_added=1, rows_removed=1,
                              rows=[_new("7", amt="4", last_name="SECRET"), gone])]))
    assert "(1 van 1 nieuw ➕, 1 van 1 weg ➖; · = gelijk)" in md
    assert "| `id` | `amt` |\n|---|---|\n| ➕ `7` | `4` |\n| ➖ `8` | `5` |" in md and "SECRET" not in md


def test_example_rows_hide_personal_data():
    def md(key, model="fct_a", text="SECRET · 7", **cells):
        rows = [_new(text, **cells), _chg(text, **{c: ("SECRET0", v) for c, v in cells.items() if v == "SECRET"})]
        return _md(_payload([_model(model, key=key, rows_added=1, rows=rows, columns=[_col("last_name", "SECRET", "SECRET")])],
                            modified=(model,)), files=(f"models/{model}.sql",))

    text = md("secret_tag, line_no", amt="1.00", last_name="SECRET")
    assert "SECRET" not in text and "| ➕ _verborgen_ · `7` | `1.00` |" in text
    assert "Voorbeeldrijen" not in md("a, line_no", last_name="SECRET", text="x · 7")
    unsplit = md("secret_tag, line_no, x", amt="1.00")
    assert "SECRET" not in unsplit and "| ➕ _verborgen_ | `1.00` |" in unsplit
    assert "SECRET" not in md("a, b", "pii_model", amt="SECRET")


def test_key_that_holds_the_separator_and_table_without_a_key():
    row = _new("a · b · c", amt="1.00")
    assert "| ➕ `a · b · c` | `1.00` |" in _md(_payload([_model("fct_a", key="x, y", rows_added=1, rows=[row])]))
    md = _md(_payload([_model("fct_a", "new", key=None, rows_added=1, rows=[row])]))
    assert "| Rij | `amt` |\n|---|---|\n| ➕ 1 | `1.00` |" in md


def test_groups_follow_the_cause():
    names = ("fct_a", "stale", "stale_below", "below_a", "below_both", "below_stale")
    models = [_model(n, columns=[_col("x")], origin="own" if n in ("fct_a", "stale", "stale_below") else "inherited",
                     inherited_from=["fct_a"]) for n in names]
    p = _payload(models, modified=("fct_a", "stale", "stale_below"),
                 edges=[("fct_a", "below_a"), ("fct_a", "below_both"), ("stale", "below_both"), ("stale", "below_stale"),
                        ("fct_a", "stale_below")])
    g = {k: [m["model"] for m in v] for k, v in C.group_models(p, {"fct_a"}, {"stale", "stale_below"}).items()}
    assert g == {"own": ["fct_a"], "down": ["below_a"], "mix": ["below_both"],
                 "other": ["below_stale", "stale", "stale_below"]}
    md = _md(p)
    assert "2 modellen verschillen terwijl het bestand niet in deze PR is gewijzigd" in md
    assert md.index("`fct_a`") < md.index("<b>Doorwerking: 1 tabel</b>") < md.index("<b>Niet van deze PR: 3 tabellen</b>")


def test_no_warning_when_every_modified_model_is_the_prs_own():
    assert "vergelijkingsbasis" not in _md(_payload([_model("fct_a")]))


def test_difference_without_changed_parent_data_is_not_the_prs():
    parent = _model("fct_a", rows_changed=0, columns=[{"name": "n", "status": "added"}])
    child = _model("below_a", origin="inherited", inherited_from=["fct_a"])
    md = _md(_payload([parent, child], edges=[("fct_a", "below_a")]))
    assert "<b>Verschil zonder gewijzigde bron: 1 tabel</b>" in md


def test_removed_rows_only_on_a_full_build():
    p = _payload([_model("fct_a", rows_removed=7)])
    assert "Rijen weg" not in _md(p)
    p["datadiff"]["ci_partial"] = False
    assert "| `fct_a` | 10 van 100 (10%) | 0 | 7 | — |" in _md(p)


def test_failed_datadiff_and_missing_page_are_said():
    md = _md(_payload([], removed_models=[{"name": "old"}]) | {"datadiff": {"enabled": False, "reason": "SECRET"}})
    assert "niet gelukt" in md and "SECRET" not in md
    assert "niet uitgerold" in md and "**Verwijderd of uitgezet:** `old`" in md


def test_values_cannot_break_the_table():
    md = _md(_payload([_model("fct_a", columns=[_col("x", "a|b`c\nd", "y" * 99)])]))
    row = next(line for line in md.splitlines() if line.startswith("| `x`"))
    assert row == "| `x` | `a\\|b'c d` → `" + "y" * 39 + "…` | 10 van 10 |"


@pytest.mark.parametrize("old, new, shown", [
    ("a" * 60 + "OLD", "a" * 60 + "NEW", "`…aaaaaaaaaaOLD` → `…aaaaaaaaaaNEW`"),
    ("a" * 60, "a" * 60 + "NEW", "`…aaaaaaaaaa` → `…aaaaaaaaaaNEW`"),
    ("a" * 60 + "x" * 50, "a" * 60 + "NEW", "`…aaaaaaaaaa" + "x" * 28 + "…` → `…aaaaaaaaaaNEW`"),
    ("OLD" + "a" * 60, "NEW" + "a" * 60, "`OLD" + "a" * 36 + "…` → `NEW" + "a" * 36 + "…`"),
    ("|" * 25 + "OLD" + "a" * 20, "|" * 25 + "NEW" + "a" * 20, "OLD" + "a" * 15 + "…` → `…" + "\\|" * 10 + "NEW"),
    ("a" * 30 + "OLD", "a" * 30 + "NEW", "`" + "a" * 30 + "OLD` → `" + "a" * 30 + "NEW`"),
    ("a" * 60, None, "`" + "a" * 39 + "…` → _leeg_")])
def test_long_texts_show_where_they_differ(old, new, shown):
    md = _md(_payload([_model("fct_a", key="id", columns=[_col("x", old, new)], rows=[_chg("1", x=(old, new))])]))
    assert md.count(shown) == 2  # in the column table and in the example row


def test_long_comment_drops_detail_before_tables():
    cols = [_col(f"c{i}", "v" * 40, "w" * 40) for i in range(8)]
    models = [_model("fct_a", columns=cols)] + [
        _model(f"m{i:03d}", columns=cols, origin="inherited", inherited_from=["fct_a"]) for i in range(120)]
    p = _payload(models, edges=[("fct_a", f"m{i:03d}") for i in range(120)])
    md = _md(p)
    assert len(md) <= C.MAX_CHARS
    assert "Waarden: <code>fct_a</code>" in md and "`m119`" in md and "**`m000`**" not in md
    small = _md(p, max_chars=3000)
    assert len(small) <= 3000 and "meer op de impactpagina" in small


def test_project_pii_reads_both_meta_places_sources_and_models():
    manifest = {
        "nodes": {
            "model.p.a": {"resource_type": "model", "name": "a", "columns": {
                "X": {"meta": {"pii": True}}, "y": {"config": {"meta": {"pii": True}}}, "z": {"meta": {"pii": False}}}},
            "model.p.b": {"resource_type": "model", "name": "b", "config": {"meta": {"pii": True}}, "columns": {}},
        },
        "sources": {"source.p.s.t": {"columns": {"q": {"meta": {"pii": True}}, "r": {}}}},
    }
    assert project_pii(manifest) == {"columns": ["q", "x", "y"], "models": ["b"]}


def test_cli_writes_the_file_and_refuses_an_empty_file_list(tmp_path, monkeypatch):
    src, files, out = tmp_path / "in.json", tmp_path / "f.txt", tmp_path / "out.md"
    src.write_text(json.dumps(_payload([_model("fct_a")])))
    files.write_text("models/fct_a.sql\n")
    monkeypatch.setattr(sys, "argv", ["x", "--input", str(src), "--changed-files", str(files), "--output", str(out)])
    assert C.main() == 0
    assert "`fct_a`" in out.read_text()
    files.write_text("\n")
    assert C.main() == 1


@pytest.mark.parametrize("kind, uid", [("nodes", "model.p.stg"), ("nodes", "seed.p.s"), ("nodes", "snapshot.p.s"),
                                       ("sources", "source.p.x.t")])
def test_a_node_marked_as_a_whole_hides_its_columns_in_the_models_below(kind, uid):
    manifest = {kind: {uid: {"name": "stg", "meta": {"pii": True}, "columns": {"Reference": {}}}}}
    p = _payload([_model("fct_a", columns=[_col("reference", "SECRET"), _col("status_code", "OPEN")])])
    p["pii"] = project_pii(manifest)
    md = _md(p)
    assert "SECRET" not in md and "`OPEN`" in md


@pytest.mark.parametrize("column", ["salesperson_code", "purchaser_code", "buyer_code", "user_id"])
def test_employee_codes_are_shown(column):
    assert "`AB1`" in _md(_payload([_model("fct_a", columns=[_col(column, "AB1")])]))
