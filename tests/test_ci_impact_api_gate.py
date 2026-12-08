"""vt-api consumer gate: which removed models block."""

from __future__ import annotations

import json
from pathlib import Path

from ci_impact.api_consumer_gate import evaluate_api_consumer_gate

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
