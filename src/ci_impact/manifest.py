"""Manifest graph helpers: node lookup, DAG closure, edges, checksums."""
from __future__ import annotations

import json
import os
from collections import deque
from pathlib import Path
from typing import Any


def load_manifest(path: Path) -> dict[str, Any]:
    if not path.exists():
        raise FileNotFoundError(f"manifest not found: {path}")
    manifest = json.loads(path.read_text())
    _fill_compiled_code(manifest, path)
    return manifest


def _fill_compiled_code(manifest: dict[str, Any], path: Path) -> None:
    """Local runs: a manifest from ``parse`` has no ``compiled_code``; take it from ``target/compiled``.

    The project root is ``CI_IMPACT_ROOT`` when set, else the folder holding ``target/``. CI manifests
    already carry the compiled SQL, so nothing is read there.
    """
    root = Path(os.environ.get("CI_IMPACT_ROOT") or path.resolve().parent.parent)
    compiled = root / "target" / "compiled"
    if not compiled.is_dir():
        return
    for uid, node in manifest.get("nodes", {}).items():
        if not uid.startswith("model.") or node.get("compiled_code"):
            continue
        f = compiled / str(node.get("package_name", "")) / str(node.get("original_file_path", ""))
        if f.is_file():
            node["compiled_code"] = f.read_text()


def model_nodes(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        uid: node
        for uid, node in manifest.get("nodes", {}).items()
        if uid.startswith("model.")
    }


def child_map(manifest: dict[str, Any]) -> dict[str, list[str]]:
    if manifest.get("child_map"):
        return manifest["child_map"]
    reverse: dict[str, list[str]] = {}
    for uid, node in manifest.get("nodes", {}).items():
        for parent in node.get("depends_on", {}).get("nodes", []):
            reverse.setdefault(parent, []).append(uid)
    return reverse


def checksum_by_name(manifest: dict[str, Any]) -> dict[str, str]:
    out: dict[str, str] = {}
    for uid, node in model_nodes(manifest).items():
        name = node.get("name", uid.split(".")[-1])
        checksum = (node.get("checksum") or {}).get("checksum", "")
        out[name] = checksum
    return out


def project_name(manifest: dict[str, Any]) -> str | None:
    return (manifest.get("metadata") or {}).get("project_name")


def project_model_names(manifest: dict[str, Any]) -> set[str]:
    """Root-package models only — excludes elementary and other installed packages."""
    project = project_name(manifest)
    return {
        n.get("name")
        for n in model_nodes(manifest).values()
        if n.get("name") and (not project or n.get("package_name") == project)
    }


def directly_modified(baseline: dict[str, Any], current: dict[str, Any]) -> set[str]:
    prev = checksum_by_name(baseline)
    curr = checksum_by_name(current)
    project_models = project_model_names(current)
    return {
        name
        for name, cs in curr.items()
        if name in project_models and (name not in prev or prev[name] != cs)
    }


def directly_modified_tests(baseline: dict[str, Any], current: dict[str, Any]) -> set[str]:
    """Root-package test nodes that are new or whose checksum changed (unique_ids).

    Singular tests carry their file checksum, so an edit shows up here. Generic tests
    carry an empty checksum in dbt, so only a new one (a new unique_id) shows up.
    """
    project = project_name(current)
    prev = {
        uid: (node.get("checksum") or {}).get("checksum", "")
        for uid, node in baseline.get("nodes", {}).items()
        if uid.startswith("test.")
    }
    out: set[str] = set()
    for uid, node in current.get("nodes", {}).items():
        if not uid.startswith("test."):
            continue
        if project and node.get("package_name") != project:
            continue
        checksum = (node.get("checksum") or {}).get("checksum", "")
        if uid not in prev or prev[uid] != checksum:
            out.add(uid)
    return out


def models_under_tests(manifest: dict[str, Any], test_uids: set[str]) -> set[str]:
    """Root-package model names the given tests read from."""
    name_by_uid = {uid: n.get("name") for uid, n in model_nodes(manifest).items()}
    project_models = project_model_names(manifest)
    out: set[str] = set()
    nodes = manifest.get("nodes", {})
    for uid in test_uids:
        for dep in (nodes.get(uid) or {}).get("depends_on", {}).get("nodes", []):
            name = name_by_uid.get(dep)
            if name and name in project_models:
                out.add(name)
    return out


def contract_or_column_changed(baseline: dict[str, Any], current: dict[str, Any]) -> set[str]:
    """Models whose YAML column contracts/types changed without a SQL checksum delta."""
    prev_by_uid = model_nodes(baseline)
    out: set[str] = set()
    for uid, node in model_nodes(current).items():
        name = node.get("name")
        if not name:
            continue
        prev = prev_by_uid.get(uid)
        if prev is None:
            out.add(name)
            continue
        curr_cols = json.dumps(node.get("columns") or {}, sort_keys=True, default=str)
        prev_cols = json.dumps(prev.get("columns") or {}, sort_keys=True, default=str)
        if curr_cols != prev_cols:
            out.add(name)
    return out


def closure(manifest: dict[str, Any], seeds: set[str], max_depth: int) -> set[str]:
    children = child_map(manifest)
    name_by_uid = {uid: n.get("name") for uid, n in model_nodes(manifest).items()}
    uid_by_name = {n.get("name"): uid for uid, n in model_nodes(manifest).items()}

    result_names: set[str] = set(seeds)
    queue: deque[tuple[str, int]] = deque()
    for name in seeds:
        uid = uid_by_name.get(name)
        if uid:
            queue.append((uid, 0))

    while queue:
        uid, depth = queue.popleft()
        if depth >= max_depth:
            continue
        for child_uid in children.get(uid, []):
            if not child_uid.startswith("model."):
                continue
            child_name = name_by_uid.get(child_uid)
            if child_name and child_name not in result_names:
                result_names.add(child_name)
                queue.append((child_uid, depth + 1))
    return result_names


def node_tags(manifest: dict[str, Any], model_name: str) -> set[str]:
    for uid, node in model_nodes(manifest).items():
        if node.get("name") == model_name:
            return set(node.get("tags") or [])
    return set()


def node_meta(manifest: dict[str, Any], model_name: str) -> dict[str, Any]:
    """Merge top-level and config.meta (dbt puts YAML ``meta:`` under config)."""
    for _uid, node in model_nodes(manifest).items():
        if node.get("name") == model_name:
            meta = (node.get("meta") or {}).copy()
            config_meta = (node.get("config") or {}).get("meta") or {}
            if isinstance(config_meta, dict):
                meta.update(config_meta)
            return meta if isinstance(meta, dict) else {}
    return {}


def node_consumers(manifest: dict[str, Any], model_name: str) -> list[str]:
    """Declared ``meta.consumers`` (vt_api / vt_exports / vt_powerbi)."""
    raw = node_meta(manifest, model_name).get("consumers") or []
    if isinstance(raw, str):
        return [raw]
    if isinstance(raw, list):
        return [str(c) for c in raw if c]
    return []


def unique_id_for_model(manifest: dict[str, Any], model_name: str) -> str | None:
    for uid, node in model_nodes(manifest).items():
        if node.get("name") == model_name:
            return uid
    return None


def dag_models_with_parents(manifest: dict[str, Any], impact_models: set[str]) -> set[str]:
    dag_models = set(impact_models)
    uid_by_name = {n.get("name"): uid for uid, n in model_nodes(manifest).items()}
    for name in list(impact_models):
        uid = uid_by_name.get(name)
        if not uid:
            continue
        for parent_uid in manifest["nodes"][uid].get("depends_on", {}).get("nodes", []):
            if not parent_uid.startswith("model."):
                continue
            parent_name = manifest["nodes"][parent_uid].get("name", "")
            if parent_name:
                dag_models.add(parent_name)
    return dag_models


def model_edges_in_dag(
    manifest: dict[str, Any], dag_models: set[str]
) -> list[dict[str, str]]:
    """Model-level ref() edges within the impact subgraph."""
    edges: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for uid, node in model_nodes(manifest).items():
        name = node.get("name", "")
        if name not in dag_models:
            continue
        for parent_uid in node.get("depends_on", {}).get("nodes", []):
            if not parent_uid.startswith("model."):
                continue
            parent_name = manifest["nodes"][parent_uid].get("name", "")
            if not parent_name or parent_name not in dag_models:
                continue
            key = (parent_name, name)
            if key in seen:
                continue
            seen.add(key)
            edges.append({"from": parent_name, "to": name})
    return edges


def parent_models_in_dag(
    manifest: dict[str, Any], model_name: str, dag_models: set[str]
) -> list[str]:
    uid_by_name = {n.get("name"): uid for uid, n in model_nodes(manifest).items()}
    uid = uid_by_name.get(model_name)
    if not uid:
        return []
    parents: list[str] = []
    for parent_uid in manifest["nodes"][uid].get("depends_on", {}).get("nodes", []):
        if not parent_uid.startswith("model."):
            continue
        parent_name = manifest["nodes"][parent_uid].get("name", "")
        if parent_name and parent_name in dag_models:
            parents.append(parent_name)
    return sorted(parents)


def _node_by_name(manifest: dict[str, Any], model_name: str) -> dict[str, Any] | None:
    for node in model_nodes(manifest).values():
        if node.get("name") == model_name:
            return node
    return None


def _meta_says_pii(holder: dict[str, Any]) -> bool:
    meta = dict(holder.get("meta") or {})
    meta.update((holder.get("config") or {}).get("meta") or {})
    return bool(meta.get("pii"))


def pii_columns(manifest: dict[str, Any], model_name: str) -> set[str] | None:
    """Lower-cased columns marked ``meta.pii`` on a model (YAML ``meta:`` or ``config: meta:``).

    ``None`` means: treat every column as personal data, because the model itself is
    marked ``meta.pii`` or the manifest does not know the model.
    """
    node = _node_by_name(manifest, model_name)
    if node is None or _meta_says_pii(node):
        return None
    return {
        str(name).lower()
        for name, col in (node.get("columns") or {}).items()
        if isinstance(col, dict) and _meta_says_pii(col)
    }


def materialized_for_model(manifest: dict[str, Any], model_name: str) -> str | None:
    node = _node_by_name(manifest, model_name)
    return ((node or {}).get("config") or {}).get("materialized")
