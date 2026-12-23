"""vt-api consumer gate: which removed models block."""

from __future__ import annotations

import json
import shutil
import sys
import tempfile
from pathlib import Path

from ci_impact.api_consumer_gate import (
    _depends_on_from_exposure_yaml,
    evaluate_api_consumer_gate,
    main as api_consumer_gate_main,
)

FIX = Path(__file__).parent / "fixtures"
PROJECT = "vantilburg_dwh"


def _off_node(name: str) -> dict:
    return {"name": name, "resource_type": "model", "package_name": PROJECT, "refs": []}


def _run(tmp_path, *, baseline_edit, current_edit):
    base = json.loads((FIX / "baseline.json").read_text())
    cur = json.loads(json.dumps(base))
    baseline_edit(base)
    current_edit(cur)
    base_path, cur_path = tmp_path / "baseline.json", tmp_path / "current.json"
    base_path.write_text(json.dumps(base))
    cur_path.write_text(json.dumps(cur))
    exposure = tmp_path / "_api__exposures.yml"
    exposure.write_text(
        "exposures:\n  - name: vt_api\n    type: application\n    depends_on:\n"
        "      - ref('exp_old')\n"
    )
    return evaluate_api_consumer_gate(
        baseline_path=base_path, current_path=cur_path, exposure_yaml=exposure
    )


def test_deleting_a_model_that_was_already_switched_off_does_not_block(tmp_path):
    status, blocked = _run(
        tmp_path,
        baseline_edit=lambda b: b.setdefault("disabled", {}).__setitem__(
            f"model.{PROJECT}.exp_old", [_off_node("exp_old")]
        ),
        current_edit=lambda c: None,
    )
    assert (status, blocked) == ("ok", [])


def test_switching_a_model_off_in_this_pr_still_blocks(tmp_path):
    def base_edit(b):
        b["nodes"][f"model.{PROJECT}.exp_old"] = {
            "name": "exp_old", "resource_type": "model", "package_name": PROJECT,
            "checksum": {"name": "sha256", "checksum": "x"}, "depends_on": {"nodes": []},
        }

    status, blocked = _run(
        tmp_path,
        baseline_edit=base_edit,
        current_edit=lambda c: c.setdefault("disabled", {}).__setitem__(
            f"model.{PROJECT}.exp_old", [_off_node("exp_old")]
        ),
    )
    assert (status, blocked) == ("blocked", ["exp_old"])


def _write(manifest: dict, path: Path) -> Path:
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def test_blocks_when_removed_model_on_vt_api_exposure():
    baseline = json.loads((FIX / "baseline.json").read_text())
    current = json.loads((FIX / "current.json").read_text())
    # Point vt_api at the model that current deleted (removed_fixture).
    baseline["exposures"] = {
        "exposure.vantilburg_dwh.vt_api": {
            "name": "vt_api",
            "depends_on": {"nodes": ["model.vantilburg_dwh.removed_fixture"]},
        }
    }
    current["exposures"] = {
        "exposure.vantilburg_dwh.vt_api": {
            "name": "vt_api",
            "depends_on": {"nodes": ["model.vantilburg_dwh.removed_fixture"]},
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        b = _write(baseline, Path(tmp) / "baseline.json")
        c = _write(current, Path(tmp) / "current.json")
        status, blocked = evaluate_api_consumer_gate(baseline_path=b, current_path=c)
    assert status == "blocked"
    assert blocked == ["removed_fixture"]


def test_blocks_when_pr_strips_exposure_ref_and_deletes_model():
    """Evasion path: delete model + drop ref from current exposure — still block via baseline."""
    baseline = json.loads((FIX / "baseline.json").read_text())
    current = json.loads((FIX / "current.json").read_text())
    baseline["exposures"] = {
        "exposure.vantilburg_dwh.vt_api": {
            "name": "vt_api",
            "depends_on": {"nodes": ["model.vantilburg_dwh.removed_fixture"]},
        }
    }
    current["exposures"] = {
        "exposure.vantilburg_dwh.vt_api": {
            "name": "vt_api",
            "depends_on": {"nodes": []},
        }
    }
    with tempfile.TemporaryDirectory() as tmp:
        b = _write(baseline, Path(tmp) / "baseline.json")
        c = _write(current, Path(tmp) / "current.json")
        status, blocked = evaluate_api_consumer_gate(baseline_path=b, current_path=c)
    assert status == "blocked"
    assert blocked == ["removed_fixture"]


def test_blocks_via_committed_yaml_when_manifests_lack_exposure():
    """Post-merge race: YAML on disk lists the model before main_state has vt_api."""
    baseline = json.loads((FIX / "baseline.json").read_text())
    current = json.loads((FIX / "current.json").read_text())
    baseline.pop("exposures", None)
    current.pop("exposures", None)
    yaml_text = """
version: 2
exposures:
  - name: vt_api
    depends_on:
      - ref('removed_fixture')
      - ref('exp_a')
"""
    with tempfile.TemporaryDirectory() as tmp:
        b = _write(baseline, Path(tmp) / "baseline.json")
        c = _write(current, Path(tmp) / "current.json")
        y = Path(tmp) / "_api__exposures.yml"
        y.write_text(yaml_text, encoding="utf-8")
        status, blocked = evaluate_api_consumer_gate(
            baseline_path=b,
            current_path=c,
            exposure_yaml=y,
        )
    assert status == "blocked"
    assert blocked == ["removed_fixture"]


def test_depends_on_from_exposure_yaml_parses_refs():
    with tempfile.TemporaryDirectory() as tmp:
        y = Path(tmp) / "exp.yml"
        y.write_text(
            "exposures:\n  - name: vt_api\n    depends_on:\n"
            "      - ref('exp_a')\n      - ref(\"exp_b\")\n",
            encoding="utf-8",
        )
        assert _depends_on_from_exposure_yaml(y) == {"exp_a", "exp_b"}


def test_ok_when_removed_model_not_on_exposure():
    status, blocked = evaluate_api_consumer_gate(
        baseline_path=FIX / "baseline.json",
        current_path=FIX / "current.json",
    )
    assert status == "ok"
    assert blocked == []


def test_baseline_missing_is_hard_failure():
    with tempfile.TemporaryDirectory() as tmp:
        missing = Path(tmp) / "nope.json"
        current = FIX / "current.json"
        status, blocked = evaluate_api_consumer_gate(
            baseline_path=missing,
            current_path=current,
        )
    assert status == "baseline_missing"
    assert blocked == []


def test_unreadable_baseline_is_hard_failure():
    with tempfile.TemporaryDirectory() as tmp:
        bad = Path(tmp) / "bad.json"
        bad.write_text("{not-json", encoding="utf-8")
        status, blocked = evaluate_api_consumer_gate(
            baseline_path=bad,
            current_path=FIX / "current.json",
        )
    assert status == "baseline_missing"


def test_ok_writes_github_step_summary(monkeypatch, tmp_path):
    baseline = tmp_path / "baseline.json"
    current = tmp_path / "current.json"
    summary = tmp_path / "summary.md"
    shutil.copy(FIX / "baseline.json", baseline)
    shutil.copy(FIX / "current.json", current)
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "api-consumer-gate",
            "--baseline-manifest",
            str(baseline),
            "--manifest",
            str(current),
        ],
    )
    assert api_consumer_gate_main() == 0
    text = summary.read_text(encoding="utf-8")
    assert "### vt-api consumer gate — ok" in text
    assert "no removed export models" in text.lower()
    assert "api-reviewed" not in text
