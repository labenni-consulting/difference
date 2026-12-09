"""publish writes the impact page where the 8760 index lists it (kind: impact) and says in one Dutch line what changed."""
from __future__ import annotations

import json

from ci_impact import publish as P
from ci_impact import demo


def test_tldr_counts_models_rows_and_risk():
    t = P.tldr(demo.build_demo_payload())
    assert t.startswith("4 van 8 modellen veranderen in de data") and "rijen verschillen" in t and t.endswith("risico high.")


def _row_payload(matched_by, rows_changed):
    m = {"model": "x", "status": "changed", "matched_by": matched_by, "rows_changed": rows_changed,
         "rows_added": 1000, "rows_removed": 1000, "sampled": None}
    return {"datadiff": {"models": [m]}, "modified": ["x"], "risk": {"level": "low"}}


def test_tldr_row_matched_counts_larger_side_keyed_counts_sum():
    assert "1.000 rijen verschillen" in P.tldr(_row_payload("row", 0))
    assert "2.000 rijen verschillen" in P.tldr(_row_payload("key", 0))
    assert "2.300 rijen verschillen" in P.tldr(_row_payload("key", 300))


def test_publish_writes_page_payload_and_frontmatter(tmp_path, monkeypatch):
    monkeypatch.setenv("FINDINGS_ROOT", str(tmp_path / "ev"))
    payload = demo.build_demo_payload()
    (tmp_path / "p.json").write_text(json.dumps(payload))
    (tmp_path / "p.html").write_text("<html>x</html>")
    md = P.publish(payload_path=tmp_path / "p.json", page_path=tmp_path / "p.html", repo="vantilburg/vt-dbt", branch="feat/x", head="abc", root="/w")
    d = tmp_path / "ev" / "vt-dbt"
    assert md == d / "impact-feat-x.md" and (d / "impact-feat-x.html").read_text() == "<html>x</html>" and (d / "impact-feat-x.json").is_file()
    text = md.read_text()
    assert "kind: impact" in text and "branch: feat/x" in text and "**TL;DR:** 4 van 8" in text
