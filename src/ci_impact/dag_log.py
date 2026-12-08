"""Render a compact build-impact DAG for CI logs, GitHub step summaries, and PR comments.

Formats:
  summary  — ASCII tables + cascade chains (default for raw GHA logs)
  tree     — indented parent→child lines (good for small graphs)
  edges    — one edge per line (grep-friendly)
  mermaid  — flowchart LR (for $GITHUB_STEP_SUMMARY and PR comments)
  ascii    — layered box rows (legacy DAG sketch; truncates wide graphs)
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from pathlib import Path
from typing import Any, Iterable, Sequence

from .manifest import (
    closure,
    dag_models_with_parents,
    directly_modified,
    load_manifest,
    model_edges_in_dag,
    project_model_names,
)
from .payload import load_config


def _layer_for_model(name: str) -> str:
    if name.startswith("stg_"):
        return "staging"
    if name.startswith("int_"):
        return "intermediate"
    if name.startswith("dim_") or name.startswith("bridge_"):
        return "core"
    if name.startswith("fct_"):
        return "facts"
    if name.startswith("agg_"):
        return "aggregations"
    if name.startswith("exp_"):
        return "exports"
    if name.startswith("snp_"):
        return "snapshots"
    return "other"


def build_subgraph(
    *,
    baseline_manifest: dict[str, Any],
    current_manifest: dict[str, Any],
    max_downstream_depth: int,
) -> dict[str, Any]:
    modified = directly_modified(baseline_manifest, current_manifest)
    impact = closure(current_manifest, modified, max_downstream_depth)
    dag_models = dag_models_with_parents(current_manifest, impact)
    project = project_model_names(current_manifest)
    dag_models &= project
    impact &= project
    modified &= project
    upstream = dag_models - impact
    downstream = impact - modified
    edges = model_edges_in_dag(current_manifest, dag_models)
    return {
        "modified": sorted(modified),
        "downstream": sorted(downstream),
        "upstream": sorted(upstream),
        "dag_models": sorted(dag_models),
        "edges": edges,
        "scope": "incremental",
    }


def build_full_subgraph(*, current_manifest: dict[str, Any]) -> dict[str, Any]:
    """All root-project models — used for daily-build (full rebuild, no defer)."""
    names = sorted(project_model_names(current_manifest))
    name_set = set(names)
    return {
        "modified": names,
        "downstream": [],
        "upstream": [],
        "dag_models": names,
        "edges": model_edges_in_dag(current_manifest, name_set),
        "scope": "full",
    }


def narrow_build_dag(subgraph: dict[str, Any]) -> dict[str, Any]:
    """Modified + deferred upstream only — for step-summary DAG (no downstream)."""
    modified = set(subgraph["modified"])
    upstream = set(subgraph["upstream"])
    focus = modified | upstream
    edges = [
        edge
        for edge in subgraph["edges"]
        if edge["from"] in focus and edge["to"] in focus
    ]
    return {
        "modified": sorted(modified & focus),
        "downstream": [],
        "upstream": sorted(upstream & focus),
        "dag_models": sorted(focus),
        "edges": edges,
        "scope": subgraph.get("scope", "incremental"),
    }


def _mermaid_id(name: str) -> str:
    return "n_" + "".join(c if c.isalnum() else "_" for c in name)


def _role(name: str, modified: set[str], downstream: set[str]) -> str:
    if name in modified:
        return "modified"
    if name in downstream:
        return "downstream"
    return "upstream"


def _pad(cell: str, width: int) -> str:
    return cell + (" " * max(0, width - len(cell)))


def _ascii_table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> str:
    """Plain + - | table for monospace CI logs."""
    if not rows and not headers:
        return ""
    col_count = len(headers) if headers else len(rows[0])
    widths = [len(h) for h in headers] if headers else [0] * col_count
    for row in rows:
        for idx, cell in enumerate(row):
            widths[idx] = max(widths[idx], len(cell))
    horiz = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def fmt_row(cells: Sequence[str]) -> str:
        padded = [_pad(cell, widths[i]) for i, cell in enumerate(cells)]
        return "| " + " | ".join(padded) + " |"

    lines = [horiz]
    if headers:
        lines.append(fmt_row(headers))
        lines.append(horiz)
    for row in rows:
        lines.append(fmt_row(row))
    lines.append(horiz)
    return "\n".join(lines)


_LAYER_WILDCARDS: dict[str, str] = {
    "staging": "stg_*",
    "intermediate": "int_*",
    "core": "dim_*/bridge_*",
    "facts": "fct_*",
    "aggregations": "agg_*",
    "exports": "exp_*",
    "snapshots": "snp_*",
}


def modified_roots(modified: set[str], edges: list[dict[str, str]]) -> list[str]:
    """Modified models that are not downstream of another modified model."""
    derived = {
        edge["to"]
        for edge in edges
        if edge["from"] in modified and edge["to"] in modified
    }
    return sorted(modified - derived)


def _collect_descendants(
    node: str,
    children_map: dict[str, list[str]],
    impact: set[str],
) -> set[str]:
    seen: set[str] = set()
    stack = list(children_map.get(node, []))
    while stack:
        name = stack.pop()
        if name not in impact or name in seen:
            continue
        seen.add(name)
        stack.extend(children_map.get(name, []))
    return seen


def _walk_spine(
    start: str,
    children_map: dict[str, list[str]],
    impact: set[str],
    *,
    max_hops: int = 3,
) -> list[str]:
    """Follow the branch with the largest downstream fan-out."""
    chain = [start]
    current = start
    for _ in range(max_hops):
        kids = [child for child in children_map.get(current, []) if child in impact]
        if not kids:
            break
        if len(kids) == 1:
            nxt = kids[0]
        else:
            nxt = max(
                kids,
                key=lambda child: len(_collect_descendants(child, children_map, impact)),
            )
        chain.append(nxt)
        current = nxt
    return chain


def summarize_model_group(names: list[str], *, max_explicit: int = 3) -> str:
    """Collapse a large sibling set into layer wildcards like int_* (20)."""
    unique = sorted(set(names))
    if not unique:
        return ""
    if len(unique) <= max_explicit:
        return ", ".join(unique)

    by_layer: dict[str, list[str]] = defaultdict(list)
    for name in unique:
        by_layer[_layer_for_model(name)].append(name)

    parts: list[str] = []
    for layer in (
        "staging",
        "intermediate",
        "core",
        "facts",
        "aggregations",
        "exports",
        "snapshots",
        "other",
    ):
        group = by_layer.get(layer, [])
        if not group:
            continue
        if len(group) <= max_explicit:
            parts.extend(group)
        else:
            label = _LAYER_WILDCARDS.get(layer, f"{layer}/*")
            parts.append(f"{label} ({len(group)})")
    return " / ".join(parts)


def _children_map(
    edges: list[dict[str, str]], impact: set[str]
) -> dict[str, list[str]]:
    children: dict[str, list[str]] = defaultdict(list)
    for edge in edges:
        if edge["from"] in impact and edge["to"] in impact:
            children[edge["from"]].append(edge["to"])
    return {name: sorted(set(kids)) for name, kids in children.items()}


def _format_branch_line(
    prefix: str,
    spine: list[str],
    *,
    children_map: dict[str, list[str]],
    impact: set[str],
) -> str:
    if not spine:
        return prefix
    tip = spine[-1]
    rest = sorted(_collect_descendants(tip, children_map, impact) - set(spine))
    chain = " ──► ".join(spine)
    if rest:
        chain += f" ──► {summarize_model_group(rest)}"
    return f"{prefix} ──► {chain}"


def render_cascade_lines(subgraph: dict[str, Any]) -> list[str]:
    """ASCII chains from each ★ root to downstream layers (why prod-slim rebuilds)."""
    if subgraph.get("scope") == "full":
        return []

    modified = set(subgraph["modified"])
    downstream = set(subgraph["downstream"])
    if not modified or not downstream:
        return []

    impact = modified | downstream
    edges = subgraph["edges"]
    children_map = _children_map(edges, impact)
    roots = modified_roots(modified, edges)
    roots.sort(
        key=lambda root: -len(_collect_descendants(root, children_map, impact))
    )
    lines: list[str] = []

    for root in roots:
        direct = children_map.get(root, [])
        if not direct:
            lines.append(f"{root} ★  (no downstream models in build scope)")
            continue

        root_label = f"{root} ★"
        indent = " " * len(root_label)
        chain_heads = [name for name in direct if children_map.get(name)]
        leaves = [name for name in direct if not children_map.get(name)]

        emitted = False
        for head in sorted(
            chain_heads,
            key=lambda name: -len(_collect_descendants(name, children_map, impact)),
        ):
            prefix = root_label if not emitted else indent
            spine = _walk_spine(head, children_map, impact)
            lines.append(
                _format_branch_line(
                    prefix,
                    spine,
                    children_map=children_map,
                    impact=impact,
                )
            )
            emitted = True

        if leaves:
            prefix = root_label if not emitted else indent
            lines.append(f"{prefix} ──► {', '.join(leaves)}")
            emitted = True

    return lines


def render_cascade_section(subgraph: dict[str, Any]) -> str:
    lines = render_cascade_lines(subgraph)
    if not lines:
        return ""
    return "\n".join(["Why downstream models rebuild:", ""] + lines)


def _role_rows(label: str, names: list[str], *, marker: str = "", max_list: int = 30) -> list[list[str]]:
    count = len(names)
    header = f"{label} ({count})"
    if not names:
        return [[header, "(none)"]]
    rows: list[list[str]] = []
    shown = names[:max_list]
    for idx, name in enumerate(shown):
        tag = f" {marker}" if marker else ""
        rows.append([header if idx == 0 else "", f"{name}{tag}"])
    if len(names) > max_list:
        rows.append(["", f"... +{len(names) - max_list} more"])
    return rows


def render_summary(subgraph: dict[str, Any], *, title: str, max_list: int = 30) -> str:
    modified = subgraph["modified"]
    downstream = subgraph["downstream"]
    upstream = subgraph["upstream"]
    dag_models = subgraph["dag_models"]
    modified_set = set(modified)
    cascade_section = render_cascade_section(subgraph)
    roots = modified_roots(modified_set, subgraph["edges"])
    derived_modified = sorted(modified_set - set(roots))

    stats = (
        f"{len(dag_models)} total | {len(modified)} modified | "
        f"{len(downstream)} downstream | {len(upstream)} upstream (deferred)"
    )

    scope_rows: list[list[str]] = []
    scope_rows.extend(
        _role_rows("★ PR roots (checksum change — trigger cascades)", roots, marker="★", max_list=max_list)
    )
    if derived_modified:
        scope_rows.append(
            [
                "also edited (downstream of ★ roots)",
                ", ".join(derived_modified),
            ]
        )
    if cascade_section:
        scope_rows.append(
            [
                "downstream (rebuild inherits from cascades above)",
                str(len(downstream)),
            ]
        )
    else:
        scope_rows.extend(_role_rows("downstream", downstream, max_list=max_list))
    scope_rows.extend(
        _role_rows(
            "upstream (deferred — read from prod, not rebuilt)",
            upstream,
            max_list=max_list,
        )
    )

    layer_order = (
        "staging",
        "intermediate",
        "core",
        "facts",
        "aggregations",
        "exports",
        "snapshots",
        "other",
    )
    by_layer: dict[str, list[str]] = defaultdict(list)
    for name in dag_models:
        by_layer[_layer_for_model(name)].append(name)

    layer_rows: list[list[str]] = []
    for layer in layer_order:
        names = sorted(by_layer.get(layer, []))
        if not names:
            continue
        tagged = [f"{name}{' ★' if name in modified_set else ''}" for name in names]
        shown = tagged[:max_list]
        for idx, model_cell in enumerate(shown):
            layer_rows.append([layer if idx == 0 else "", model_cell])
        if len(tagged) > max_list:
            layer_rows.append(["", f"... +{len(tagged) - max_list} more"])

    lines = [title, stats, ""]
    if cascade_section:
        lines.extend([cascade_section, ""])
    lines.extend(
        [
            _ascii_table(["section", "models"], scope_rows),
            "",
            _ascii_table(["layer", "models"], layer_rows),
        ]
    )
    return "\n".join(lines)


def render_edges(subgraph: dict[str, Any]) -> str:
    modified = set(subgraph["modified"])
    lines = ["# parent -> child  (★ = modified)"]
    for edge in sorted(subgraph["edges"], key=lambda e: (e["from"], e["to"])):
        left = edge["from"] + (" ★" if edge["from"] in modified else "")
        right = edge["to"] + (" ★" if edge["to"] in modified else "")
        lines.append(f"{left} -> {right}")
    return "\n".join(lines)


def render_tree(subgraph: dict[str, Any], *, max_nodes: int = 40) -> str:
    """Forest of modified-root trees (upstream parents shown inline)."""
    modified = set(subgraph["modified"])
    dag_models = set(subgraph["dag_models"])
    children: dict[str, list[str]] = defaultdict(list)
    parents: dict[str, list[str]] = defaultdict(list)
    for edge in subgraph["edges"]:
        children[edge["from"]].append(edge["to"])
        parents[edge["to"]].append(edge["from"])
    for key in (children, parents):
        for name in key:
            key[name] = sorted(set(key[name]))

    roots = sorted(n for n in dag_models if not parents.get(n))
    if not roots:
        roots = sorted(modified) or sorted(dag_models)[:1]

    lines = ["# impact forest (★ = modified)"]
    seen: set[str] = set()
    node_budget = max_nodes

    def walk(name: str, prefix: str, is_last: bool) -> None:
        nonlocal node_budget
        if node_budget <= 0:
            return
        if name in seen and prefix:
            lines.append(f"{prefix}{'└── ' if is_last else '├── '}{name} (…)")
            return
        seen.add(name)
        node_budget -= 1
        branch = "└── " if is_last else "├── "
        star = " ★" if name in modified else ""
        lines.append(f"{prefix}{branch}{name}{star}")
        child_prefix = prefix + ("    " if is_last else "│   ")
        kids = [c for c in children.get(name, []) if c in dag_models]
        for idx, child in enumerate(kids):
            walk(child, child_prefix, idx == len(kids) - 1)

    for idx, root in enumerate(roots):
        if node_budget <= 0:
            lines.append("… truncated")
            break
        if idx:
            lines.append("")
        walk(root, "", idx == len(roots) - 1)
    return "\n".join(lines)


# GitHub PR comments render mermaid natively; cap node count so comments stay readable.
PR_COMMENT_DAG_MAX_NODES = 30
PR_COMMENT_DAG_MAX_NODES_LAYERED = 80


def subgraph_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Build an incremental impact subgraph from a CI-impact payload."""
    modified = set(payload.get("modified") or [])
    impact = set(payload.get("impact_models") or [])
    nodes = modified | impact
    if payload.get("dag_models"):
        nodes &= set(payload["dag_models"])
    edges = [
        edge
        for edge in (payload.get("model_edges") or [])
        if edge.get("from") in nodes and edge.get("to") in nodes
    ]
    return {
        "modified": sorted(modified & nodes),
        "downstream": sorted((impact - modified) & nodes),
        "upstream": [],
        "dag_models": sorted(nodes),
        "edges": edges,
        "scope": "incremental",
    }


def render_pr_comment_dag(
    payload: dict[str, Any],
    *,
    max_nodes: int = PR_COMMENT_DAG_MAX_NODES,
) -> str:
    """Mermaid DAG for the slim-CI impact PR comment (modified + downstream)."""
    subgraph = subgraph_from_payload(payload)
    node_count = len(subgraph["dag_models"])
    if node_count == 0:
        return ""

    ci_url = payload.get("ci_page_url", "")
    header = (
        "### Build impact DAG\n\n"
        "★ = directly modified · downstream nodes inherit the rebuild\n\n"
    )
    if node_count <= max_nodes:
        return header + render_mermaid(subgraph, focus=False) + "\n"
    if node_count <= PR_COMMENT_DAG_MAX_NODES_LAYERED:
        layered = header + render_layer_pipeline_mermaid(subgraph) + "\n"
        if ci_url:
            layered += (
                f"\n_{node_count} models — [open interactive graph]({ci_url}) "
                "for per-model edges._\n"
            )
        return layered
    if ci_url:
        return (
            header
            + f"_DAG has {node_count} models — view the "
            f"[interactive graph]({ci_url})._\n"
        )
    return header + f"_DAG has {node_count} models — open the CI impact workspace._\n"


def render_mermaid(subgraph: dict[str, Any], *, focus: bool = False) -> str:
    if focus:
        subgraph = narrow_build_dag(subgraph)
    if subgraph.get("scope") == "full":
        return render_layer_pipeline_mermaid(subgraph)

    modified = set(subgraph["modified"])
    downstream = set(subgraph["downstream"])
    if not subgraph["dag_models"]:
        return "_No models in build DAG._"
    lines = ["```mermaid", "flowchart LR"]
    for name in subgraph["dag_models"]:
        label = name.replace('"', "'")
        if name in modified:
            label += " ★"
        role = _role(name, modified, downstream)
        lines.append(f'  {_mermaid_id(name)}["{label}"]')
        lines.append(f"  class {_mermaid_id(name)} {role}")
    for edge in subgraph["edges"]:
        lines.append(
            f"  {_mermaid_id(edge['from'])} --> {_mermaid_id(edge['to'])}"
        )
    lines.extend(
        [
            "  classDef modified fill:#9fd8c7,stroke:#1b2a41,stroke-width:2px,color:#1b2a41",
            "  classDef upstream fill:#f5efe6,stroke:#6b7280,color:#1b2a41",
            "  classDef downstream fill:#e8f4f8,stroke:#1b2a41,color:#1b2a41",
            "```",
        ]
    )
    return "\n".join(lines)


def render_layer_pipeline_mermaid(subgraph: dict[str, Any]) -> str:
    """Layer-level pipeline for full rebuilds (too many models for a node-per-model DAG)."""
    layer_order = (
        "staging",
        "intermediate",
        "core",
        "facts",
        "aggregations",
        "exports",
        "snapshots",
        "other",
    )
    by_layer: dict[str, list[str]] = defaultdict(list)
    for name in subgraph["dag_models"]:
        by_layer[_layer_for_model(name)].append(name)
    present = [layer for layer in layer_order if by_layer.get(layer)]
    if not present:
        return "_No project models in manifest._"

    lines = ["```mermaid", "flowchart LR"]
    prev_id: str | None = None
    for layer in present:
        count = len(by_layer[layer])
        node_id = f"layer_{layer}"
        lines.append(f'  {node_id}["{layer} ({count})"]')
        if prev_id:
            lines.append(f"  {prev_id} --> {node_id}")
        prev_id = node_id
    lines.append("```")
    return "\n".join(lines)


def render_full_rebuild_summary(subgraph: dict[str, Any], *, title: str) -> str:
    layer_order = (
        "staging",
        "intermediate",
        "core",
        "facts",
        "aggregations",
        "exports",
        "snapshots",
        "other",
    )
    by_layer: dict[str, list[str]] = defaultdict(list)
    for name in subgraph["dag_models"]:
        by_layer[_layer_for_model(name)].append(name)

    layer_rows = [
        [layer, str(len(sorted(by_layer[layer])))]
        for layer in layer_order
        if by_layer.get(layer)
    ]
    stats = f"{len(subgraph['dag_models'])} project models · full rebuild (all layers)"
    return "\n".join(
        [
            title,
            stats,
            "",
            _ascii_table(["layer", "models"], layer_rows),
        ]
    )


def render_ascii(subgraph: dict[str, Any], *, max_cols: int = 72, max_rows: int = 8) -> str:
    """Layered left→right boxes. Readable only for small graphs."""
    edges = subgraph["edges"]
    if not edges:
        return "# ascii dag: (no edges — single-node or empty graph)"

    # Kahn topological layers
    indeg: dict[str, int] = defaultdict(int)
    outgoing: dict[str, list[str]] = defaultdict(list)
    nodes = set(subgraph["dag_models"])
    for edge in edges:
        outgoing[edge["from"]].append(edge["to"])
        indeg[edge["to"]] += 1
        indeg.setdefault(edge["from"], 0)
    for n in nodes:
        indeg.setdefault(n, 0)

    layers: list[list[str]] = []
    frontier = sorted(n for n in nodes if indeg[n] == 0)
    visited: set[str] = set()
    while frontier and len(layers) < max_rows:
        layer = sorted(frontier)
        layers.append(layer)
        visited.update(layer)
        next_frontier: list[str] = []
        for name in layer:
            for child in outgoing.get(name, []):
                indeg[child] -= 1
                if indeg[child] == 0 and child not in visited:
                    next_frontier.append(child)
        frontier = sorted(set(next_frontier))

    modified = set(subgraph["modified"])
    lines = ["# ascii layered dag (★ = modified)"]
    for row_idx, layer in enumerate(layers):
        boxes = []
        for name in layer:
            short = name if len(name) <= 24 else name[:21] + "..."
            if name in modified:
                short += "★"
            boxes.append(f"[{short}]")
        row = " --> ".join(boxes)
        if len(row) > max_cols:
            row = row[: max_cols - 3] + "..."
        lines.append(row)
        if row_idx < len(layers) - 1:
            lines.append(" " * (len(row) // 2) + "|")
    if frontier or len(visited) < len(nodes):
        lines.append(f"... ({len(nodes)} nodes — use summary format for large graphs)")
    return "\n".join(lines)


def render_all_formats(subgraph: dict[str, Any], *, title: str) -> dict[str, str]:
    if subgraph.get("scope") == "full":
        return {
            "summary": render_full_rebuild_summary(subgraph, title=title),
            "tree": render_full_rebuild_summary(subgraph, title=title),
            "edges": render_edges(subgraph),
            "mermaid": render_mermaid(subgraph, focus=False),
            "ascii": render_layer_pipeline_mermaid(subgraph),
        }
    return {
        "summary": render_summary(subgraph, title=title),
        "tree": render_tree(subgraph),
        "edges": render_edges(subgraph),
        "mermaid": render_mermaid(subgraph, focus=True),
        "ascii": render_ascii(subgraph),
    }


def render_step_summary(subgraph: dict[str, Any], *, title: str) -> str:
    """GHA job summary: focused build DAG (modified + deferred upstream) or layer pipeline."""
    if subgraph.get("scope") == "full":
        body = render_full_rebuild_summary(subgraph, title=title)
        mermaid = render_layer_pipeline_mermaid(subgraph)
        return f"## {title}\n\n{body.splitlines()[1]}\n\n{mermaid}\n"

    narrow = narrow_build_dag(subgraph)
    stats = (
        f"{len(narrow['dag_models'])} in DAG | "
        f"{len(narrow['modified'])} modified ★ | "
        f"{len(narrow['upstream'])} deferred upstream"
    )
    downstream_n = len(subgraph.get("downstream") or [])
    if downstream_n:
        stats += f" | {downstream_n} downstream rebuilds"
    cascade = render_cascade_section(subgraph)
    mermaid = render_mermaid(subgraph, focus=True)
    cascade_block = f"\n\n```\n{cascade}\n```\n" if cascade else "\n"
    return f"## {title}\n\n{stats}{cascade_block}\n{mermaid}\n"


def write_github_step_summary(markdown: str) -> None:
    summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not summary_path:
        return
    with open(summary_path, "a", encoding="utf-8") as fh:
        if os.path.getsize(summary_path) > 0:
            fh.write("\n---\n\n")
        fh.write(markdown)
        if not markdown.endswith("\n"):
            fh.write("\n")


def emit_build_dag(
    *,
    baseline: Path | None,
    current: Path,
    title: str,
    log_format: str = "summary",
    also_step_summary: bool = True,
    max_downstream_depth: int | None = None,
    scope: str = "incremental",
) -> None:
    cfg = load_config()
    depth = max_downstream_depth or int(cfg.get("max_downstream_depth", 6))
    current_manifest = load_manifest(current)

    if scope == "full":
        subgraph = build_full_subgraph(current_manifest=current_manifest)
    else:
        if baseline is None or not baseline.exists():
            print("WARNING: baseline manifest missing — skipping DAG preview.")
            return
        subgraph = build_subgraph(
            baseline_manifest=load_manifest(baseline),
            current_manifest=current_manifest,
            max_downstream_depth=depth,
        )

    if not subgraph["dag_models"]:
        print("No models in build scope — skipping DAG preview.")
        return

    formats = render_all_formats(subgraph, title=title)
    print(formats[log_format])

    if also_step_summary:
        write_github_step_summary(render_step_summary(subgraph, title=title))


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print build-impact DAG for CI logs")
    parser.add_argument("--baseline-manifest", type=Path, default=None)
    parser.add_argument("--current-manifest", type=Path, required=True)
    parser.add_argument("--title", default="Build impact DAG")
    parser.add_argument(
        "--scope",
        choices=("incremental", "full"),
        default="incremental",
        help="incremental: state:modified+ subgraph; full: all project models (daily-build)",
    )
    parser.add_argument(
        "--format",
        choices=("summary", "tree", "edges", "mermaid", "ascii", "all"),
        default="summary",
        help="Log format (default: summary — ASCII tables for raw GHA logs)",
    )
    parser.add_argument(
        "--compare-formats",
        action="store_true",
        help="Print all formats with separators (for research / tuning)",
    )
    parser.add_argument("--max-downstream-depth", type=int, default=None)
    parser.add_argument(
        "--no-step-summary",
        action="store_true",
        help="Do not append mermaid to $GITHUB_STEP_SUMMARY",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    cfg = load_config()
    depth = args.max_downstream_depth or int(cfg.get("max_downstream_depth", 6))
    current_manifest = load_manifest(args.current_manifest)

    if args.scope == "full":
        subgraph = build_full_subgraph(current_manifest=current_manifest)
    else:
        if args.baseline_manifest is None:
            parser.error("--baseline-manifest is required when --scope=incremental")
        subgraph = build_subgraph(
            baseline_manifest=load_manifest(args.baseline_manifest),
            current_manifest=current_manifest,
            max_downstream_depth=depth,
        )

    if args.compare_formats or args.format == "all":
        for fmt, body in render_all_formats(subgraph, title=args.title).items():
            print("\n" + "#" * 72)
            print(f"## format: {fmt}")
            print("#" * 72)
            print(body)
        return 0

    emit_build_dag(
        baseline=args.baseline_manifest,
        current=args.current_manifest,
        title=args.title,
        log_format=args.format,
        also_step_summary=not args.no_step_summary,
        max_downstream_depth=depth,
        scope=args.scope,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
