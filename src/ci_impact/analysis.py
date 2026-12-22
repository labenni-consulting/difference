"""Change analysis: column/contract diffs, exposures, tests, build status, git diff."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from .manifest import child_map, disabled_nodes, model_nodes, _node_by_name


def column_lineage_for_model(
    manifest: dict[str, Any], model_name: str
) -> list[dict[str, str]]:
    try:
        from docglow.lineage.column_parser import parse_column_lineage
    except ImportError:
        return []

    for _uid, node in model_nodes(manifest).items():
        if node.get("name") != model_name:
            continue
        sql = node.get("compiled_code") or ""
        if not sql.strip():
            return []
        parsed = parse_column_lineage(
            sql, dialect="postgres", known_columns=list((node.get("columns") or {}).keys()) or None
        )
        rows: list[dict[str, str]] = []
        for out_col, deps in parsed.items():
            for dep in deps:
                rows.append(
                    {
                        "output_column": out_col,
                        "source_table": dep.source_table,
                        "source_column": dep.source_column,
                        "transformation": dep.transformation,
                        "expression": dep.expression or "",
                    }
                )
        return rows
    return []


def _columns_by_name(manifest: dict[str, Any], model_name: str) -> set[str]:
    for node in model_nodes(manifest).values():
        if node.get("name") == model_name:
            return {c for c in (node.get("columns") or {})}
    return set()


def column_changes_for_model(
    baseline: dict[str, Any], current: dict[str, Any], model_name: str
) -> dict[str, list[str]]:
    """Added / removed columns for a model, diffed from manifest `columns` keys.

    Works without compiled_code — surfaces the actual schema change a PR makes
    even when column lineage cannot be parsed.
    """
    prev = _columns_by_name(baseline, model_name)
    curr = _columns_by_name(current, model_name)
    new_model = not prev
    return {
        "added": sorted(curr - prev),
        "removed": sorted(prev - curr),
        "new_model": new_model,
    }


def tests_for_closure(
    manifest: dict[str, Any],
    impact_models: set[str],
    run_results: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Tests guarding the impact closure, with pass/fail when run_results given.

    Coverage (which tests exist) comes from the manifest and is always available.
    Status is enriched from run_results.json when the slim-CI run provides it.
    """
    name_by_uid = {uid: n.get("name") for uid, n in model_nodes(manifest).items()}
    impact_uids = {uid for uid, n in name_by_uid.items() if n in impact_models}

    result_by_uid: dict[str, dict[str, Any]] = {}
    if run_results:
        for r in run_results.get("results", []):
            uid = r.get("unique_id", "")
            if uid.startswith("test."):
                result_by_uid[uid] = r

    tests: list[dict[str, Any]] = []
    for uid, node in manifest.get("nodes", {}).items():
        if not uid.startswith("test."):
            continue
        dep_uids = node.get("depends_on", {}).get("nodes", [])
        covered = sorted(
            {name_by_uid[d] for d in dep_uids if d in impact_uids}
        )
        if not covered:
            continue
        res = result_by_uid.get(uid) or {}
        tests.append(
            {
                "name": node.get("name", uid.split(".")[-1]),
                "models": covered,
                "column": node.get("column_name"),
                "status": res.get("status"),
                "failures": res.get("failures"),
                "message": res.get("message"),
            }
        )
    tests.sort(key=lambda t: (t["models"], t["name"]))

    have_status = any(t["status"] for t in tests)
    passed = sum(1 for t in tests if t["status"] in ("pass", "success"))
    failed = sum(
        1 for t in tests if t["status"] in ("fail", "error", "warn")
    )
    return {
        "total": len(tests),
        "have_status": have_status,
        "passed": passed if have_status else None,
        "failed": failed if have_status else None,
        "tests": tests,
    }


def contract_changes_for_model(
    baseline: dict[str, Any], current: dict[str, Any], model_name: str
) -> dict[str, Any]:
    """Contract-relevant schema changes from manifest column metadata.

    Mirrors dbt's breaking-change rules for contracted models: removed columns
    and data_type changes are breaking; added columns are not.
    """
    prev = _node_by_name(baseline, model_name)
    curr = _node_by_name(current, model_name)
    prev_cols = (prev or {}).get("columns") or {}
    curr_cols = (curr or {}).get("columns") or {}
    enforced = bool(
        (((curr or {}).get("config") or {}).get("contract") or {}).get("enforced")
    )

    def dtype(col: dict[str, Any]) -> str | None:
        return ((col.get("data_type") or "").strip().lower()) or None

    breaking: list[dict[str, Any]] = []
    for name in sorted(prev_cols):
        if name not in curr_cols:
            breaking.append(
                {"column": name, "kind": "removed", "from": dtype(prev_cols[name]), "to": None}
            )
        else:
            pt, ct = dtype(prev_cols[name]), dtype(curr_cols[name])
            if pt and ct and pt != ct:
                breaking.append(
                    {"column": name, "kind": "type_changed", "from": pt, "to": ct}
                )
    added = sorted(set(curr_cols) - set(prev_cols))
    return {"enforced": enforced, "breaking": breaking, "added": added}


def _ref_names(node: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for ref in node.get("refs") or []:
        name = ref.get("name") if isinstance(ref, dict) else (ref[-1] if ref else None)
        if name:
            out.add(name)
    return out


def _add_path(entry: dict[str, Any], node: dict[str, Any]) -> None:
    """The model file of a removed model, so a reader can tell whether this PR removed it."""
    if node.get("original_file_path"):
        entry["path"] = node["original_file_path"]


def removed_models(
    baseline: dict[str, Any], current: dict[str, Any]
) -> list[dict[str, Any]]:
    """Models in the baseline that the PR deletes or switches off, with the
    children they used to feed (now orphaned / re-pointed).

    A model that was already switched off (``enabled=false``) and is now deleted
    counts too, flagged ``was_disabled``: nothing built it, but its file, tests and
    any leftover table go with it. A model the PR switches off is flagged
    ``now_disabled``.

    Scoped to the root project package — installed-package models (elementary,
    dbt_artifacts, …) differ between a prod-built baseline and a locally-parsed
    manifest and would otherwise show as spurious removals.
    """
    project = (current.get("metadata") or {}).get("project_name")

    def own(n: dict[str, Any]) -> bool:
        return not project or n.get("package_name") == project

    prev = {n.get("name"): uid for uid, n in model_nodes(baseline).items() if own(n)}
    prev_off = {n.get("name"): n for n in disabled_nodes(baseline, ("model.",)).values() if own(n)}
    curr_names = {n.get("name") for n in model_nodes(current).values()}
    curr_off = {n.get("name") for n in disabled_nodes(current, ("model.",)).values() if own(n)}
    bchild = child_map(baseline)
    bname = {uid: n.get("name") for uid, n in model_nodes(baseline).items()}
    off_readers = {
        n.get("name"): _ref_names(n)
        for n in disabled_nodes(baseline, ("model.",)).values()
        if own(n)
    }
    out: list[dict[str, Any]] = []
    for name in sorted(set(prev) - curr_names):
        children = sorted(
            bname[c]
            for c in bchild.get(prev[name], [])
            if c.startswith("model.") and bname.get(c)
        )
        entry: dict[str, Any] = {"name": name, "former_children": children}
        _add_path(entry, model_nodes(baseline)[prev[name]])
        if name in curr_off:
            entry["now_disabled"] = True
        out.append(entry)
    for name in sorted(set(prev_off) - set(prev) - curr_names - curr_off):
        children = sorted(n for n, refs in off_readers.items() if name in refs)
        entry = {"name": name, "former_children": children, "was_disabled": True}
        _add_path(entry, prev_off[name])
        out.append(entry)
    return sorted(out, key=lambda r: r["name"])


def exposures_impact(
    current: dict[str, Any], affected_models: set[str]
) -> list[dict[str, Any]]:
    """dbt exposures (Power BI reports/dashboards) downstream of a changed model."""
    name_by_uid = {uid: n.get("name") for uid, n in model_nodes(current).items()}
    out: list[dict[str, Any]] = []
    for exp in (current.get("exposures") or {}).values():
        dep_models = sorted(
            {
                name_by_uid[d]
                for d in exp.get("depends_on", {}).get("nodes", [])
                if d in name_by_uid
            }
        )
        triggers = sorted(set(dep_models) & affected_models)
        if triggers:
            out.append(
                {
                    "name": exp.get("name"),
                    "label": exp.get("label") or exp.get("name"),
                    "type": exp.get("type"),
                    "url": exp.get("url"),
                    "maturity": (exp.get("maturity") or {})
                    if isinstance(exp.get("maturity"), dict)
                    else exp.get("maturity"),
                    "triggered_by": triggers,
                }
            )
    out.sort(key=lambda e: e.get("name") or "")
    return out


def tested_columns(current: dict[str, Any]) -> set[tuple[str, str]]:
    """(model, column) pairs that carry a column-level test."""
    name_by_uid = {uid: n.get("name") for uid, n in model_nodes(current).items()}
    out: set[tuple[str, str]] = set()
    for uid, node in current.get("nodes", {}).items():
        if not uid.startswith("test."):
            continue
        col = node.get("column_name")
        if not col:
            continue
        for d in node.get("depends_on", {}).get("nodes", []):
            mn = name_by_uid.get(d)
            if mn:
                out.add((mn, col))
    return out


def build_status_from_run_results(
    run_results: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for r in (run_results or {}).get("results", []):
        uid = r.get("unique_id", "")
        if uid.startswith("model."):
            out[uid.split(".")[-1]] = {
                "status": r.get("status"),
                "message": r.get("message"),
                "execution_time": r.get("execution_time"),
            }
    return out


def git_diff_for_path(
    path: str | None, base_ref: str, root: str | None = None
) -> str | None:
    if not path:
        return None
    try:
        out = subprocess.run(
            ["git", "diff", f"{base_ref}...HEAD", "--", path],
            cwd=root or os.getcwd(),
            capture_output=True,
            text=True,
            timeout=20,
        )
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def _git_stdout(args: list[str], root: str | None = None) -> str | None:
    try:
        out = subprocess.run(
            ["git", *args],
            cwd=root or os.getcwd(),
            capture_output=True,
            text=True,
            timeout=10,
        )
        if out.returncode != 0:
            return None
        return out.stdout.strip() or None
    except Exception:  # noqa: BLE001
        return None


def current_commit_sha(root: str | None = None) -> str | None:
    override = (os.environ.get("CI_IMPACT_COMMIT") or "").strip()
    if override:
        return override[:9] if len(override) >= 12 else override
    pr_head = (os.environ.get("GITHUB_PR_HEAD_SHA") or "").strip()
    if pr_head:
        return pr_head[:9]
    sha = _git_stdout(["rev-parse", "--short", "HEAD"], root)
    if sha:
        return sha
    gh_sha = (os.environ.get("GITHUB_SHA") or "").strip()
    return gh_sha[:9] if gh_sha else None


def current_branch(root: str | None = None) -> str | None:
    override = (os.environ.get("CI_IMPACT_BRANCH") or "").strip()
    if override:
        return override
    branch = _git_stdout(["branch", "--show-current"], root)
    if branch:
        return branch
    gh_head = (os.environ.get("GITHUB_HEAD_REF") or "").strip()
    if gh_head:
        return gh_head
    gh_ref = (os.environ.get("GITHUB_REF_NAME") or "").strip()
    if gh_ref and not gh_ref.endswith("/merge"):
        return gh_ref
    if _git_stdout(["rev-parse", "--verify", "HEAD"], root):
        return "detached"
    return None


def current_worktree(root: str | None = None) -> str | None:
    override = (os.environ.get("CI_IMPACT_WORKTREE") or "").strip()
    if override:
        return override
    if os.environ.get("DBT_IN_CONTAINER"):
        return "slim-ci"
    if os.environ.get("GITHUB_ACTIONS"):
        return "github-actions"
    top = _git_stdout(["rev-parse", "--show-toplevel"], root)
    if top:
        return top
    if root:
        return str(Path(root).resolve())
    return None
