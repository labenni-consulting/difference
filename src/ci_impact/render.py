#!/usr/bin/env python3
"""Render a static CI impact workspace page for preview docglow (/ci/index.html)."""
from __future__ import annotations

import argparse
import html
import copy
import json
import os
from pathlib import Path


def short_worktree(wt: str | None) -> str:
    raw = (wt or "").strip().rstrip("/")
    if not raw:
        return "—"
    if "/" not in raw:
        return raw
    marker = "/.claude/worktrees/"
    if marker in raw:
        prefix, rest = raw.split(marker, 1)
        repo = prefix.rsplit("/", 1)[-1]
        return f"{repo}{marker}{rest}" if repo else f".claude/worktrees/{rest}"
    parts = [p for p in raw.split("/") if p]
    if len(parts) >= 2:
        parent, leaf = parts[-2], parts[-1]
        if parent != leaf and ("worktree" in parent.lower() or parent.startswith("vt-dbt")):
            return f"{parent}/{leaf}"
    return parts[-1] if parts else raw


def render_page(payload: dict) -> str:
    from .triage import triage

    payload = triage(copy.deepcopy(payload))
    data_json = json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")
    pr = html.escape(str(payload.get("pr_number", "")))
    pr_query = f"?pr={pr}" if pr else ""
    generated = html.escape(payload.get("generated_at", ""))
    subgraph = html.escape(payload.get("lineage_subgraph_url", ""))
    # Per-model DAG view of the impact endpoint — docglow's pinned-subgraph
    # explorer is layered-only, so the embedded view uses the DAG-capable
    # per-model lineage instead.
    primary_lineage = html.escape(payload.get("primary_lineage_url", "") or subgraph)
    pr_url = html.escape(payload.get("pr_url", ""))
    worktree_raw = (payload.get("worktree") or "").strip()
    worktree_short = short_worktree(worktree_raw)
    worktree_title = (
        f' title="{html.escape(worktree_raw)}"'
        if worktree_raw and worktree_raw != worktree_short
        else ""
    )
    branch_label = html.escape((payload.get("branch") or "").strip() or "—")
    commit_label = html.escape((payload.get("commit_sha") or "").strip() or "—")
    built_in = sorted({r["ci_schema"] for r in payload.get("row_stats") or [] if r.get("ci_schema")})
    schema_label = (", ".join(f"<code>{html.escape(x)}</code>" for x in built_in) if built_in
                    else f'<code>{html.escape(payload.get("ci_schema_prefix", ""))}_*</code>')
    pr_meta = ""
    if pr_url and str(pr).isdigit():
        pr_meta += f' · <a href="{pr_url}" target="_blank" rel="noopener">PR #{pr} on GitHub ↗</a>'

    _assets = Path(__file__).with_name("assets")
    css = (_assets / "ci_impact_page.css").read_text().rstrip()
    js = (_assets / "ci_impact_page.js").read_text().rstrip()
    diff_js = (_assets / "ci_impact_diff.js").read_text().rstrip()
    lineage_js = (_assets / "ci_impact_lineage.js").read_text().rstrip()
    test_js = (_assets / "ci_impact_test.js").read_text().rstrip()

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <meta name="color-scheme" content="light dark" />
  <title>CI impact — PR {pr}</title>
  <style>
{css}
  </style>
  <script>
    // The embedded docglow lineage shares this origin's localStorage and reads
    // its layout from "dg-lineage-layout" (default would be dag, but the toggle
    // persists "layered"). Force DAG (topological) for the impact subgraph.
    try {{ localStorage.setItem('dg-lineage-layout', 'dag'); }} catch (_) {{}}
  </script>
</head>
<body>
  <div class="app">
  <aside class="side">
    <header>
      <h1>dbt slim-CI impact — PR {pr}</h1>
      <dl class="git-state" data-testid="git-state">
        <div><dt>worktree</dt><dd{worktree_title}><code>{html.escape(worktree_short)}</code></dd></div>
        <div><dt>branch</dt><dd><code>{branch_label}</code></dd></div>
        <div><dt>commit</dt><dd><code>{commit_label}</code></dd></div>
      </dl>
      <p>Generated {generated} · schema {schema_label}{pr_meta}</p>
    </header>
    <nav class="tabs" role="tablist" aria-label="CI impact views">
      <a href="/ci/overview{pr_query}" data-tab="overview" role="tab">Overview</a>
      <a href="/ci/diff{pr_query}" data-tab="diff" role="tab">Data diff</a>
      <a href="/ci/lineage{pr_query}" data-tab="lineage" role="tab">Lineage</a>
    </nav>
    <div class="side-label">Models</div>
    <nav id="diff-tree" data-testid="diff-tree" aria-label="Models in this PR"></nav>
    <div class="side-label" id="test-tree-label" hidden>Tests</div>
    <nav id="test-tree" data-testid="test-tree" aria-label="Changed and deleted tests in this PR"></nav>
  </aside>
  <main>
    <section id="overview" class="panel active">
      <div id="risk-banner"></div>
      <div class="card" id="pr-does-card" hidden>
        <h2>What this PR does</h2>
        <div id="pr-does-root"></div>
      </div>
      <div id="ci-exclude-banner" hidden></div>
      <div id="incremental-gate-banner" hidden></div>
      <div class="kpi-row" id="overview-kpis"></div>
      <div class="card" id="overview-results-card">
        <h2>Result per model</h2>
        <div id="overview-results"></div>
      </div>
      <div class="card" id="contract-card" hidden>
        <h2>Contract changes</h2>
        <p class="section-lead">Schema changes to <strong>contracted</strong> models. Datatype changes and dropped columns are breaking for the Power BI SLA.</p>
        <div id="contract-root"></div>
      </div>
      <div class="card" id="exposures-card" hidden>
        <h2>Power BI / downstream exposures</h2>
        <p class="section-lead">dbt exposures (reports, dashboards, semantic models) downstream of the changed models. With a data diff, only those reading data this PR changed are listed first.</p>
        <div id="exposures-root"></div>
      </div>
      <div class="card" id="removed-card" hidden>
        <h2>Removed models</h2>
        <p class="section-lead">Models deleted or switched off in this PR and the children that depended on them.</p>
        <div id="removed-root"></div>
      </div>
      <details class="ddsec" id="what-changed-card">
        <summary>Schema and SQL changes <span class="muted">— per modified model, from the manifest</span></summary>
        <div id="what-changed-root"></div>
      </details>
      <details class="ddsec" id="tests-card">
        <summary>Checks <span class="muted" id="tests-sum"></span></summary>
        <p class="section-lead">dbt checks guarding the changed models. Coverage comes from the manifest; pass/fail is shown when the slim-CI run reports it.</p>
        <div id="tests-root"></div>
      </details>
    </section>
    <section id="diff" class="panel">
      <p id="diff-summary"></p>
      <nav class="secbar" id="secbar" aria-label="Sections of this model">
        <a href="#sec-summary">Summary</a><a href="#sec-columns">Columns</a><a href="#sec-rows">Rows</a><a href="#sec-code">Code</a>
        <a href="#columns">Column lineage</a>
      </nav>
      <div id="diff-layout">
        <div id="diff-main"></div>
      </div>
      <details id="columns" class="ddsec" data-testid="sec-columns" open>
        <summary>Column lineage <span class="muted">— field changes and where each column comes from</span></summary>
        <div id="columns-root"></div>
        <p id="columns-empty" class="muted" hidden>No column lineage edges for models in this closure.</p>
      </details>
    </section>
    <section id="test" class="panel">
      <div id="test-main" data-testid="test-main"></div>
    </section>
    <section id="lineage" class="panel">
      <div class="card" id="lineage-graph-card">
        <h2>Impact graph</h2>
        <p class="section-lead">Each model is coloured by what the data diff found. Click a model to open its diff.</p>
        <div class="lin-legend" id="lin-legend"></div>
        <div class="lin-wrap">
          <div id="lin-graph" data-testid="lineage-graph"></div>
          <aside id="lin-col" class="lin-panel"></aside>
        </div>
      </div>
      <div class="card" id="lineage-card"></div>
    </section>
  </main>
  </div>
  <script id="ci-impact-data" type="application/json">{data_json}</script>
  <script>
{js}
  </script>
  <script>
{diff_js}
  </script>
  <script>
{lineage_js}
  </script>
  <script>
{test_js}
  </script>
</body>
</html>
"""


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", type=Path, required=True, help="ci_impact.json path")
    parser.add_argument(
        "--output",
        type=Path,
        default=Path("target/docglow/ci/index.html"),
        help="Output HTML path",
    )
    args = parser.parse_args()
    payload = json.loads(args.input.read_text())
    backfill_root = os.environ.get("CI_IMPACT_ROOT") or (
        os.environ.get("VT_DBT_ROOT") if os.environ.get("GITHUB_ACTIONS") else None
    )
    if backfill_root or os.environ.get("GITHUB_ACTIONS"):
        from .analysis import current_branch, current_commit_sha, current_worktree

        if not payload.get("worktree"):
            payload["worktree"] = current_worktree(backfill_root)
        if not payload.get("branch"):
            payload["branch"] = current_branch(backfill_root)
        if not payload.get("commit_sha"):
            payload["commit_sha"] = current_commit_sha(backfill_root)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(render_page(payload))
    print(f"Wrote {args.output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
