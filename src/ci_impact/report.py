#!/usr/bin/env python3
"""Build a PR impact markdown report after slim-CI (runs on the self-hosted runner with PG access).

Compares the CI-built schema (dbt_ci_<pr>_*) against prod defer baseline tables
for models in the modified+ closure. Embeds a mermaid build-impact DAG in the PR
comment (modified + downstream); links to docglow for interactive column lineage.
Row counts from PG when CI tables exist.

Upload report + ci_impact.json to ADLS for the GitHub workflow and preview page.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from .dag_log import render_pr_comment_dag
from .labels import (
    CI_EXCLUDE_EFFECTS_MD,
    CI_EXCLUDE_INTRO_MD,
    CI_EXCLUDE_LIST_SUFFIX,
    CI_EXCLUDE_TAG,
    INCREMENTAL_GATE_INTRO_MD,
    INCREMENTAL_GATE_KEY,
    RISK_ICONS,
    SECTION_TITLES,
)
from .payload import build_impact_payload, load_config


def _ci_excluded_modified(payload: dict) -> list[str]:
    """Modified models tagged ``ci_exclude`` (from payload; empty if absent)."""
    return list(payload.get("ci_excluded_modified") or [])


def _markdown_ci_exclude_section(names: list[str]) -> list[str]:
    if not names:
        return []
    lines = [
        f"### ⚠️ {SECTION_TITLES[CI_EXCLUDE_TAG]}",
        "",
        CI_EXCLUDE_INTRO_MD,
        "",
    ]
    for effect in CI_EXCLUDE_EFFECTS_MD:
        lines.append(f"- {effect}")
    lines.append("")
    for name in names:
        lines.append(f"- `{name}`")
    lines.append("")
    return lines


def _markdown_incremental_gate_section(gate: dict | None) -> list[str]:
    if not gate or not gate.get("triggered"):
        return []
    lines = [
        f"### ⚠️ {SECTION_TITLES[INCREMENTAL_GATE_KEY]}",
        "",
        INCREMENTAL_GATE_INTRO_MD,
        "",
        "**Incremental models modified**",
        "",
    ]
    for name in gate.get("incremental_modified") or []:
        lines.append(f"- `{name}`")
    consumers = gate.get("consumer_downstream") or []
    if consumers:
        lines.extend(["", "**Consumer exports in impact**", ""])
        for name in consumers:
            lines.append(f"- `{name}`")
    exposures = gate.get("exposures") or []
    if exposures:
        lines.extend(["", "**Power BI exposures in impact**", ""])
        for label in exposures:
            lines.append(f"- {label}")
    lines.extend(["", "**Checklist**", ""])
    for item in gate.get("checklist") or []:
        lines.append(f"- [ ] {item}")
    lines.append("")
    return lines



TEST_LIST_CAP = 50


def _capped_names(names: list[str], cap: int = TEST_LIST_CAP) -> list[str]:
    """Bullet list of test names, cut at ``cap`` so a large PR stays under GitHub's comment limit."""
    lines = [f"- `{name}`" for name in names[:cap]]
    if len(names) > cap:
        lines.append(f"- … and {len(names) - cap} more")
    return lines


DATADIFF_ROW_CAP = 15
DATADIFF_COLUMN_CAP = 3


def _fmt_n(n: object) -> str:
    return f"{n:,}" if isinstance(n, int) else "—"


def _datadiff_columns(cols: list[dict]) -> str:
    """Column names with their changed-row count; names only, never values."""
    changed = sorted(
        (c for c in cols if c.get("status") == "changed"),
        key=lambda c: -(c.get("changed_rows") or 0),
    )
    parts = [
        f"`{c['name']}` ({_fmt_n(c['changed_rows'])})" if c.get("changed_rows") else f"`{c['name']}` (type)"
        for c in changed[:DATADIFF_COLUMN_CAP]
    ]
    if len(changed) > DATADIFF_COLUMN_CAP:
        parts.append(f"+{len(changed) - DATADIFF_COLUMN_CAP} more")
    parts += [f"+`{c['name']}`" for c in cols if c.get("status") == "added"]
    parts += [f"−`{c['name']}`" for c in cols if c.get("status") == "removed"]
    return ", ".join(parts) or "—"


def _datadiff_row(m: dict) -> str:
    status = m.get("status")
    rows = f"{_fmt_n(m.get('rows_prod'))} → {_fmt_n(m.get('rows_ci'))}"
    if status == "new":
        counts = ["new model", "", ""]
    elif status == "no_key":
        counts = ["no key", "", ""]
    elif status == "error":
        counts = ["diff failed", "", ""]
    else:
        counts = [_fmt_n(m.get(k)) for k in ("rows_changed", "rows_added", "rows_removed")]
    sample = (m.get("sampled") or {}).get("keep_one_in")
    note = f" _(sample 1 in {sample})_" if sample else ""
    return f"| `{m['model']}`{note} | {rows} | " + " | ".join(counts) + f" | {_datadiff_columns(m.get('columns') or [])} |"


def _markdown_datadiff_section(payload: dict) -> list[str]:
    """Row and column counts per diffed model. The comment sits outside the Entra
    login, so it carries counts and column names only: no sample rows, value
    transitions or error text (those stay on the page)."""
    dd = payload.get("datadiff") or {}
    models = dd.get("models") or []
    if not dd.get("enabled") or not models:
        return []

    def weight(m: dict) -> int:
        return sum(m.get(k) or 0 for k in ("rows_changed", "rows_added", "rows_removed"))

    differing = sorted((m for m in models if m.get("status") != "identical"), key=lambda m: -weight(m))
    identical = sorted(m["model"] for m in models if m.get("status") == "identical")
    lines = ["", "### Data diff (prod → CI)", ""]
    summary = f"**{len(differing)}** model(s) differ, **{len(identical)}** identical"
    if dd.get("skipped"):
        summary += f", {len(dd['skipped'])} not diffed"
    lines += [summary + ". Counts only; sample rows are on the CI impact page.", ""]
    if differing:
        lines += [
            "| model | rows prod → CI | rows changed | added | removed | columns changed (rows) |",
            "|-------|----------------|--------------|-------|---------|------------------------|",
        ]
        lines += [_datadiff_row(m) for m in differing[:DATADIFF_ROW_CAP]]
        if len(differing) > DATADIFF_ROW_CAP:
            lines.append(f"\n_… and {len(differing) - DATADIFF_ROW_CAP} more on the CI impact page._")
    if identical:
        lines += ["", "<details><summary>Identical models</summary>", "",
                  ", ".join(f"`{n}`" for n in identical), "", "</details>"]
    return lines


def _markdown_from_payload(payload: dict) -> str:
    cfg = load_config()
    marker = cfg.get("comment_marker", "### 📊 dbt slim-CI impact")
    pr_number = payload["pr_number"]
    modified = set(payload.get("modified", []))
    impact_models = set(payload.get("impact_models", []))
    downstream = impact_models - modified
    ci_excluded = set(_ci_excluded_modified(payload))

    risk = payload.get("risk") or {}
    risk_icon = RISK_ICONS.get(risk.get("level"), "")
    commit = payload.get("commit_sha")
    commit_meta = f" · commit `{commit}`" if commit else ""

    lines = [
        marker,
        "",
        f"_Last updated: {payload.get('generated_at', 'unknown')} (UTC) — slim-CI run._{commit_meta}",
        "",
        f"PR **#{pr_number}** — models rebuilt in `{payload.get('ci_schema_prefix', f'dbt_ci_{pr_number}')}_*` "
        "vs prod defer baseline.",
        "",
    ]
    if risk:
        lines.append(
            f"{risk_icon} **{str(risk.get('level', '')).upper()} RISK** — "
            + "; ".join(risk.get("reasons") or [])
        )
        lines.append("")
    lines.extend(
        [
            f"**[Open CI impact workspace]({payload['ci_page_url']})** — risk, contract, exposures, "
            "data diff, AI summaries, lineage (Entra login).",
            "",
        ]
    )
    lines.extend(_markdown_ci_exclude_section(sorted(ci_excluded)))
    lines.extend(
        _markdown_incremental_gate_section(
            payload.get("incremental_full_refresh_gate")
        )
    )
    dag_block = render_pr_comment_dag(payload)
    if dag_block:
        lines.extend([dag_block.rstrip(), ""])
    if payload.get("modified"):
        lines.extend(["**Directly modified**", ""])
        for name in payload["modified"]:
            suffix = CI_EXCLUDE_LIST_SUFFIX if name in ci_excluded else ""
            lines.append(f"- `{name}`{suffix}")
    modified_tests = payload.get("modified_tests") or []
    if modified_tests:
        lines.extend(["", "**Changed tests**", ""])
        lines.extend(_capped_names(modified_tests))
    removed_tests = payload.get("removed_tests") or []
    if removed_tests:
        lines.extend(["", "**Removed tests**", ""])
        lines.extend(_capped_names(removed_tests))
    removed_models = payload.get("removed_models") or []
    if removed_models:
        lines.extend(["", "**Removed models**", ""])
        for r in removed_models:
            note = (
                " (was already switched off)" if r.get("was_disabled")
                else " (switched off)" if r.get("now_disabled") else ""
            )
            lines.append(f"- `{r['name']}`{note}")
    if downstream:
        heading = (
            "**Models read by the changed tests**"
            if (modified_tests or removed_tests) and not modified
            else "**Impact closure (downstream)**"
        )
        lines.extend(["", heading, ""])
        for name in sorted(downstream):
            lines.append(f"- `{name}`")

    changed = [
        m
        for m in payload.get("models", [])
        if m.get("modified") and m.get("column_changes")
    ]
    if changed:
        lines.extend(["", "### What changed", ""])
        for m in changed:
            cc = m["column_changes"]
            tag = " _(new model)_" if cc.get("new_model") else ""
            parts = []
            if cc.get("added"):
                parts.append("+ " + ", ".join(f"`{c}`" for c in cc["added"]))
            if cc.get("removed"):
                parts.append("− " + ", ".join(f"`{c}`" for c in cc["removed"]))
            detail = "; ".join(parts) or "SQL changed; no column add/remove"
            lines.append(f"- `{m['name']}`{tag} — {detail}")

    lines.extend(_markdown_datadiff_section(payload))

    tests = payload.get("tests") or {}
    if tests.get("total"):
        if tests.get("have_status"):
            failed = tests.get("failed") or 0
            icon = "❌" if failed else "✅"
            summary = (
                f"{icon} **{tests.get('passed', 0)} passed"
                + (f", {failed} failed" if failed else "")
                + f"** of {tests['total']} checks"
            )
        else:
            summary = f"{tests['total']} checks cover the changed models (run status not captured)"
        lines.extend(["", f"### {SECTION_TITLES['tests']}", "", summary])
    untested = payload.get("untested_new_columns") or []
    if untested:
        cols = ", ".join(
            f"`{u['model']}.{c}`" for u in untested for c in u["columns"]
        )
        lines.append(f"- ⚠️ new column(s) without a check: {cols}")

    contract = [
        m
        for m in payload.get("models", [])
        if (m.get("contract_changes") or {}).get("breaking")
        and (m.get("contract_changes") or {}).get("enforced")
    ]
    if contract:
        lines.extend(["", "### ⚠️ Contract breaking changes", ""])
        for m in contract:
            for b in m["contract_changes"]["breaking"]:
                frm = f" ({b.get('from')} → {b.get('to')})" if b.get("to") else ""
                lines.append(f"- `{m['name']}.{b['column']}` — {b['kind']}{frm}")

    exposures = payload.get("exposures") or []
    if exposures:
        lines.extend(["", "### Power BI exposures affected", ""])
        for e in exposures:
            trig = ", ".join(f"`{t}`" for t in e.get("triggered_by", []))
            url = f" — [open]({e['url']})" if e.get("url") else ""
            lines.append(
                f"- **{e.get('label') or e.get('name')}** ({e.get('type', '?')}) ← {trig}{url}"
            )

    lines.extend(
        [
            "",
            "### Interactive lineage (docglow)",
            "",
            f"- [**Pinned impact subgraph**]({payload['lineage_subgraph_url']})",
            f"- [**CI impact page**]({payload['ci_page_url']})",
            "",
            "| model | modified | column lineage |",
            "|-------|----------|----------------|",
        ]
    )
    for model in payload.get("models", []):
        name = model["name"]
        if model.get("modified"):
            mod = "yes"
        else:
            mod = "downstream"
        lineage = model.get("docglow", {}).get("lineage")
        link = f"[open in docglow]({lineage})" if lineage else "—"
        lines.append(f"| `{name}` | {mod} | {link} |")

    row_stats = payload.get("row_stats") or []
    stats_error = payload.get("stats_error")
    lines.extend(["", "### Table statistics", ""])
    if stats_error:
        lines.append(f"_Table statistics skipped: {stats_error}_")
    elif row_stats:
        lines.append("| model | prod rows | ci rows | Δ |")
        lines.append("|-------|-----------|---------|---|")
        for row in row_stats:
            prod_n = row.get("prod_rows")
            ci_n = row.get("ci_rows")
            delta = row.get("delta")
            prod_s = prod_n if prod_n is not None else "—"
            ci_s = ci_n if ci_n is not None else "—"
            if delta is not None:
                delta_s = f"{delta:+d}" if delta else "0"
            else:
                delta_s = "—"
            note = (
                f" _({CI_EXCLUDE_TAG})_"
                if row.get("model") in ci_excluded and ci_n is None
                else ""
            )
            lines.append(
                f"| `{row['model']}`{note} | {prod_s} | {ci_s} | {delta_s} |"
            )
    else:
        lines.append("_No row statistics collected._")

    lines.extend(
        [
            "",
            "### Column-level edges",
            "",
            "Summary from manifest `compiled_code`. Use docglow or the CI impact page for the full graph.",
            "",
        ]
    )
    for model in payload.get("models", []):
        if not model.get("modified"):
            continue
        col_edges = model.get("column_edges") or []
        lines.append("<details>")
        lines.append(
            f"<summary><code>{model['name']}</code> — {len(col_edges)} edges</summary>"
        )
        lines.append("")
        if col_edges:
            lines.append("| output_column | source | transformation |")
            lines.append("|---------------|--------|----------------|")
            for edge in col_edges[:20]:
                lines.append(
                    f"| `{edge['output_column']}` | "
                    f"`{edge['source_table']}.{edge['source_column']}` | "
                    f"{edge['transformation']} |"
                )
            if len(col_edges) > 20:
                lines.append(f"| … | +{len(col_edges) - 20} more | |")
        else:
            lines.append("_No column lineage parsed._")
        lines.append("")
        lines.append("</details>")
        lines.append("")

    return "\n".join(lines)


def _upload_blob(blob_name: str, path: Path) -> None:
    import subprocess

    root = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())
    upload_state = root / "scripts" / "ci" / "upload_state.py"
    if not upload_state.exists():
        upload_state = Path(__file__).resolve().parent.parent / "upload_state.py"
    subprocess.run(
        [
            sys.executable,
            str(upload_state),
            "--blob-name",
            blob_name,
            str(path),
        ],
        check=True,
    )


def _upload_report(pr_number: str, body: str) -> None:
    import tempfile

    blob_name = f"ci/state/pr-impact/pr-{pr_number}/report.md"
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as tmp:
        tmp.write(body)
        tmp_path = Path(tmp.name)
    try:
        _upload_blob(blob_name, tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _upload_payload(pr_number: str, payload: dict) -> None:
    import tempfile

    blob_name = f"ci/state/pr-impact/pr-{pr_number}/ci_impact.json"
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tmp:
        json.dump(payload, tmp, indent=2)
        tmp_path = Path(tmp.name)
    try:
        _upload_blob(blob_name, tmp_path)
    finally:
        tmp_path.unlink(missing_ok=True)


def build_report(
    *,
    pr_number: str,
    baseline_manifest: Path,
    current_manifest: Path,
    pg_dsn: str | None,
    force: bool,
    run_results_path: Path | None = None,
    prod_baseline_manifest: Path | None = None,
    tests_manifest: Path | None = None,
) -> tuple[str, dict] | None:
    payload = build_impact_payload(
        pr_number=pr_number,
        baseline_manifest=baseline_manifest,
        current_manifest=current_manifest,
        pg_dsn=pg_dsn,
        force=force,
        run_results_path=run_results_path,
        prod_baseline_manifest=prod_baseline_manifest,
        tests_manifest=tests_manifest,
    )
    if not payload:
        return None
    return _markdown_from_payload(payload), payload


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True, help="GitHub PR number")
    parser.add_argument(
        "--manifest",
        type=Path,
        default=Path("/dbt/target/manifest.json"),
        help="Post-build manifest (CI)",
    )
    parser.add_argument(
        "--baseline-manifest",
        type=Path,
        default=Path("/tmp/prod_state/manifest.json"),
        help="Diff baseline manifest (PR-vs-main; main-HEAD parse manifest)",
    )
    parser.add_argument(
        "--prod-baseline-manifest",
        type=Path,
        default=None,
        help=(
            "Prod baseline manifest with real dbt_prod_* relation_names — used by "
            "parity to resolve the PROD side. Defaults to --baseline-manifest, but "
            "the main-HEAD parse manifest resolves to a parse-only schema, so pass "
            "the global prod baseline here for real prod-vs-CI comparison."
        ),
    )
    parser.add_argument(
        "--run-results",
        type=Path,
        default=Path("/dbt/target/run_results.json"),
        help="dbt run_results.json from slim-CI (for test pass/fail)",
    )
    parser.add_argument(
        "--tests-manifest",
        type=Path,
        default=None,
        help=(
            "Manifest from `dbt compile` of the changed tests (plus their base-branch copies "
            "named ci_old__<test> by default, config test_diff_old_prefix); gives each changed test its own page with a result diff"
        ),
    )
    parser.add_argument(
        "--output",
        type=Path,
        help="Write markdown locally (default: stdout if not --upload)",
    )
    parser.add_argument(
        "--payload-output",
        type=Path,
        help="Write ci_impact.json locally",
    )
    parser.add_argument(
        "--upload",
        action="store_true",
        help="Upload report.md + ci_impact.json to ADLS for GH workflow",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Report even when pilot tag filter would skip",
    )
    args = parser.parse_args()

    pg_dsn = os.environ.get("PR_IMPACT_PG_DSN")
    if not pg_dsn and os.environ.get("DBT_PASSWORD_PRD"):
        host = os.environ.get("DBT_PG_HOST")
        dbname = os.environ.get("DBT_PG_DBNAME")
        if host and dbname:
            user = os.environ.get("DBT_PG_USER", "dbt")
            pg_dsn = (
                f"host={host} port=5432 dbname={dbname} "
                f"sslmode=require user={user} password={os.environ['DBT_PASSWORD_PRD']}"
            )

    try:
        result = build_report(
            pr_number=args.pr,
            baseline_manifest=args.baseline_manifest,
            current_manifest=args.manifest,
            pg_dsn=pg_dsn,
            force=args.force,
            run_results_path=args.run_results,
            prod_baseline_manifest=args.prod_baseline_manifest,
            tests_manifest=args.tests_manifest,
        )
    except FileNotFoundError as exc:
        print(f"WARNING: {exc}", file=sys.stderr)
        return 0

    if not result:
        print(
            "Skipping CI impact upload: no dbt models changed vs baseline "
            "(CI-only, workflow, or docs PR — manifest checksum diff is empty).",
            file=sys.stderr,
        )
        print(
            "Preview docglow will deploy without /ci impact page until a "
            "model-changing PR runs slim-CI.",
            file=sys.stderr,
        )
        print("ci_impact_skipped=no_modified_models")
        return 0

    report, payload = result

    if (
        (payload.get("datadiff") or {}).get("enabled")
        and not os.environ.get("CI_IMPACT_SKIP_AI")
        and not os.environ.get("PYTEST_CURRENT_TEST")
    ):
        try:
            from .enrich_ai import enrich_payload_with_ai

            enrich_payload_with_ai(payload, manifest_path=args.manifest)
        except Exception as exc:  # noqa: BLE001 — fail-soft
            print(f"WARNING: AI summary enrichment skipped: {exc}", file=sys.stderr)

    if args.output:
        args.output.write_text(report)
        print(f"Wrote {args.output}")
    elif not args.upload:
        print(report)

    if args.payload_output:
        args.payload_output.write_text(json.dumps(payload, indent=2))
        print(f"Wrote {args.payload_output}")

    if args.upload:
        _upload_report(args.pr, report)
        _upload_payload(args.pr, payload)
        modified = payload.get("modified") or []
        print(
            f"Uploaded CI impact artifacts for PR {args.pr} "
            f"({len(modified)} modified model(s)) → "
            f"ci/state/pr-impact/pr-{args.pr}/ci_impact.json"
        )
        print("ci_impact_uploaded=1")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
