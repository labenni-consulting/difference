"""Local manifests come from `parse` without compiled SQL; the impact page reads it from target/compiled."""
from __future__ import annotations

import json

from ci_impact.analysis import column_lineage_for_model
from ci_impact.manifest import load_manifest

SQL = "select *\nfrom raw.t"


def _manifest(tmp_path, with_code=False):
    node = {"name": "m", "package_name": "pk", "original_file_path": "models/m.sql", "columns": {"a": {}, "b": {}}}
    if with_code:
        node["compiled_code"] = "select 1 as keep_me"
    mf = tmp_path / "target" / "manifest.json"
    mf.parent.mkdir(parents=True)
    mf.write_text(json.dumps({"nodes": {"model.pk.m": node}}))
    c = tmp_path / "target" / "compiled" / "pk" / "models"
    c.mkdir(parents=True)
    (c / "m.sql").write_text(SQL)
    return mf


def test_compiled_code_is_read_from_target_compiled_when_the_manifest_has_none(tmp_path):
    m = load_manifest(_manifest(tmp_path))
    assert m["nodes"]["model.pk.m"]["compiled_code"] == SQL


def test_compiled_code_already_in_the_manifest_is_kept(tmp_path):
    m = load_manifest(_manifest(tmp_path, with_code=True))
    assert m["nodes"]["model.pk.m"]["compiled_code"] == "select 1 as keep_me"


def test_select_star_models_get_column_edges_from_the_manifest_columns(tmp_path):
    m = load_manifest(_manifest(tmp_path))
    cols = {e["output_column"] for e in column_lineage_for_model(m, "m")}
    assert {"a", "b"} <= cols
