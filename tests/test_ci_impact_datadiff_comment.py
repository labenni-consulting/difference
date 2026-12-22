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
    assert "| `status_code` | _leeg_ → `N/A` | 10 |" in md
    assert "1 op de 20" in md and "https://x/ci/diff?pr=1" in md


@pytest.mark.parametrize("column", ["secret_tag", "last_name", "customer_email", "ship_to_post_code", "phone_no_2"])
def test_personal_data_is_hidden_by_tag_and_by_name(column):
    added = {"name": f"{column}", "status": "added", "values": [{"value": "SECRET", "rows": 1}]}
    for col in (_col(column, "SECRET", "SECRET"), added):
        md = _md(_payload([_model("fct_a", columns=[col])]))
        assert "SECRET" not in md
        assert f"`{column}` | _verborgen_" in md


def test_allowed_column_is_shown_although_tagged():
    p = _payload([_model("fct_a", columns=[_col("customer_no", "301", "302")])])
    assert "`301` → `302`" in _md(p)
    assert "`301`" not in _md(p, cfg={})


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


def test_groups_follow_the_cause():
    names = ("fct_a", "stale", "below_a", "below_both", "below_stale")
    models = [_model(n, columns=[_col("x")], origin="own" if n in ("fct_a", "stale") else "inherited",
                     inherited_from=["fct_a"]) for n in names]
    p = _payload(models, modified=("fct_a", "stale"),
                 edges=[("fct_a", "below_a"), ("fct_a", "below_both"), ("stale", "below_both"), ("stale", "below_stale")])
    g = {k: [m["model"] for m in v] for k, v in C.group_models(p, {"fct_a"}, {"stale"}).items()}
    assert g == {"own": ["fct_a"], "down": ["below_a"], "mix": ["below_both"], "other": ["below_stale", "stale"]}
    md = _md(p)
    assert "1 model verschilt terwijl het bestand niet in deze PR is gewijzigd" in md
    assert md.index("`fct_a`") < md.index("<b>Doorwerking: 1 tabel</b>") < md.index("<b>Niet van deze PR: 2 tabellen</b>")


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
    assert row == "| `x` | `a\\|b'c d` → `" + "y" * 39 + "…` | 10 |"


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
