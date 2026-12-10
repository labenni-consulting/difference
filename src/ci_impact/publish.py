#!/usr/bin/env python3
"""Put a locally built impact page on the Impact tab of the 8760 index (``~/.claude/evaluations/<repo>/impact-<branch>.*``)."""
from __future__ import annotations

import argparse
import copy
import json
import os
import shutil
from datetime import datetime, timezone
from pathlib import Path


def evaluations_root() -> Path:
    return Path(os.environ.get("FINDINGS_ROOT") or Path.home() / ".claude" / "evaluations")


def differing_rows(m: dict) -> int:
    """Rows that differ in one model. Row-matched models count a changed row as one removed plus one added, so the larger side is the row count."""
    if m.get("matched_by") == "row":
        return max(m.get("rows_added") or 0, m.get("rows_removed") or 0)
    return (m.get("rows_changed") or 0) + (m.get("rows_added") or 0) + (m.get("rows_removed") or 0)


def tldr(payload: dict) -> str:
    """One Dutch line: how many models changed in the data, how many rows, and what could not be compared."""
    from .triage import triage

    payload = triage(copy.deepcopy(payload))  # same verdict as the page
    models = (payload.get("datadiff") or {}).get("models") or []
    names = set(payload.get("modified") or []) | set(payload.get("impact_models") or []) | {m["model"] for m in models}
    from_pr = [m for m in models if m.get("cause") != "not_pr"]
    changed = [m for m in from_pr if m.get("status") not in ("identical", "error")]
    rows = sum(differing_rows(m)
               * ((m.get("sampled") or {}).get("keep_one_in") or 1) for m in from_pr)
    not_built = [m["model"] for m in models if m.get("status") == "error"]
    level = (payload.get("risk") or {}).get("level", "low")
    parts = [f"{len(changed)} van {len(names)} modellen veranderen in de data"]
    if models:
        parts.append(f"{rows:,} rijen verschillen".replace(",", "."))
    if not_built:
        parts.append(f"{len(not_built)} niet gebouwd")
    return ", ".join(parts) + f"; risico {level}."


def publish(*, payload_path: Path, page_path: Path, repo: str, branch: str, head: str = "", root: str = "", base: str = "main") -> Path:
    payload = json.loads(payload_path.read_text())
    stem = "impact-" + branch.replace("/", "-")
    dest = evaluations_root() / repo.split("/")[-1]
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(page_path, dest / f"{stem}.html")
    shutil.copyfile(payload_path, dest / f"{stem}.json")
    md = dest / f"{stem}.md"
    md.write_text(
        "---\nkind: impact\n"
        f"repo: {repo}\nbranch: {branch}\npr: none\nreviewed_head: {head}\nroot: {root}\nbase: {base}\n"
        f"command: /impact-branch\ndate: {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}\n---\n\n"
        f"## Report\n\n## {branch}\n\n**TL;DR:** {tldr(payload)}\n"
    )
    return md


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--payload", type=Path, required=True)
    ap.add_argument("--page", type=Path, required=True)
    ap.add_argument("--repo", required=True, help="owner/name")
    ap.add_argument("--branch", required=True)
    ap.add_argument("--head", default="")
    ap.add_argument("--root", default="")
    ap.add_argument("--base", default="main")
    a = ap.parse_args()
    md = publish(payload_path=a.payload, page_path=a.page, repo=a.repo, branch=a.branch, head=a.head, root=a.root, base=a.base)
    print(f"http://127.0.0.1:8760/p/{md.parent.name}/{md.stem}.html")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
