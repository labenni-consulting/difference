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


def _dump(value: Any) -> str:
    return json.dumps(value, sort_keys=True, default=str)


def _unit_tests(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return manifest.get("unit_tests") or {}


def _root_test_entries(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Root-package ``test.`` nodes and ``unit_test.`` entries, by unique_id."""
    project = project_name(manifest)
    out: dict[str, dict[str, Any]] = {}
    for uid, node in manifest.get("nodes", {}).items():
        if uid.startswith("test."):
            out[uid] = node
    for uid, node in _unit_tests(manifest).items():
        if uid.startswith("unit_test."):
            out[uid] = node
    return {
        uid: node
        for uid, node in out.items()
        if not project or node.get("package_name") == project
    }


def _test_fingerprint(uid: str, node: dict[str, Any]) -> str:
    """What makes a test count as edited: checksum, else its unrendered config/kwargs (unit tests: their data)."""
    raw = node.get("checksum")
    # Nodes carry {"name", "checksum"}; dbt unit tests carry the checksum as a plain string.
    checksum = raw.get("checksum", "") if isinstance(raw, dict) else (raw or "")
    if uid.startswith("unit_test."):
        if checksum:
            return checksum
        return _dump({k: node.get(k) for k in ("given", "expect", "overrides", "config")})
    # Compare the config as written, not as rendered: a severity like
    # "{{ 'warn' if target.name == 'ci' else 'error' }}" renders differently per
    # target, so the rendered config differs between a baseline and a PR manifest
    # parsed under different targets. dbt's own state:modified does the same.
    config = node.get("unrendered_config")
    if config is None:
        config = node.get("config")
    return _dump([checksum, config, (node.get("test_metadata") or {}).get("kwargs")])


def test_entry_of(manifest: dict[str, Any], uid: str) -> dict[str, Any]:
    return (
        manifest.get("nodes", {}).get(uid)
        or _unit_tests(manifest).get(uid)
        or ((manifest.get("disabled") or {}).get(uid) or [{}])[0]
    )


def test_display_name_of(manifest: dict[str, Any], uid: str) -> str:
    return test_entry_of(manifest, uid).get("name", uid)


def directly_modified_tests(baseline: dict[str, Any], current: dict[str, Any]) -> set[str]:
    """Root-package tests (``test.`` and dbt unit tests) that are new or edited (unique_ids).

    Singular tests are edited when their file checksum changes. Generic tests carry an
    empty checksum, so they are edited when their ``config`` or ``test_metadata.kwargs``
    differ. Unit tests compare their checksum, else their given/expect/overrides/config.
    """
    prev = {uid: _test_fingerprint(uid, n) for uid, n in _root_test_entries(baseline).items()}
    return {
        uid
        for uid, node in _root_test_entries(current).items()
        if uid not in prev or prev[uid] != _test_fingerprint(uid, node)
    }


def disabled_nodes(manifest: dict[str, Any], prefixes: tuple[str, ...]) -> dict[str, dict[str, Any]]:
    """Switched-off nodes (``enabled=false``) whose unique_id starts with a prefix.

    dbt keeps them as a list per uid under ``disabled``, not under ``nodes``; the first entry
    is returned. All packages: callers filter on the root package where they need to.
    """
    return {
        uid: entries[0]
        for uid, entries in (manifest.get("disabled") or {}).items()
        if uid.startswith(prefixes) and entries
    }


def _disabled_root_tests(manifest: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Root-package tests switched off (``enabled=false``, or on a switched-off model)."""
    project = project_name(manifest)
    return {
        uid: node
        for uid, node in disabled_nodes(manifest, ("test.", "unit_test.")).items()
        if not project or node.get("package_name") == project
    }


def removed_tests(baseline: dict[str, Any], current: dict[str, Any]) -> set[str]:
    """Root-package tests (incl. unit tests) in the baseline that no longer exist (unique_ids).

    A test that was already switched off and is now deleted counts too; one the PR
    only switches off does not (it still exists).
    """
    now = _root_test_entries(current)
    gone = set(_root_test_entries(baseline)) | set(_disabled_root_tests(baseline))
    return {
        uid
        for uid in gone
        if uid not in now
        and uid not in current.get("nodes", {})
        and uid not in _unit_tests(current)
        and uid not in (current.get("disabled") or {})
    }


def _models_read_by(
    entries: dict[str, dict[str, Any]], source: dict[str, Any], keep: set[str]
) -> set[str]:
    """Names of root-package models (in ``keep``) that the given tests read.

    ``source`` resolves model uids to names; a unit test without a usable
    ``depends_on`` falls back to its ``model`` field.
    """
    name_by_uid = {uid: n.get("name") for uid, n in model_nodes(source).items()}
    out: set[str] = set()
    for node in entries.values():
        found = {
            name_by_uid.get(dep)
            for dep in (node.get("depends_on") or {}).get("nodes", [])
        } & keep
        model = node.get("model")
        if not found and isinstance(model, str) and model in keep:
            found = {model}
        out |= found
    return out


def models_under_tests(manifest: dict[str, Any], test_uids: set[str]) -> set[str]:
    """Root-package model names the given tests read from."""
    entries = {uid: test_entry_of(manifest, uid) for uid in test_uids}
    return _models_read_by(entries, manifest, project_model_names(manifest))


def models_under_removed_tests(
    baseline: dict[str, Any], current: dict[str, Any], test_uids: set[str]
) -> set[str]:
    """Root-package models that still exist in current and were read by the removed tests."""
    entries = {uid: test_entry_of(baseline, uid) for uid in test_uids}
    return _models_read_by(entries, baseline, project_model_names(current))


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


def project_pii(*manifests: dict[str, Any]) -> dict[str, list[str]]:
    """``meta.pii`` of the whole project, in any of the manifests: lower-cased column names, and models marked as a whole.

    Columns go by name over all models and sources, not per model as in ``pii_columns``: a
    column often keeps its name in a model that does not repeat the mark. A model, seed,
    snapshot or source marked as a whole marks every column its YAML names.
    """
    nodes = [node for m in manifests for node in (*(m.get("nodes") or {}).values(), *(m.get("sources") or {}).values())]
    return {
        "columns": sorted({
            str(name).lower()
            for node in nodes
            for name, col in (node.get("columns") or {}).items()
            if _meta_says_pii(node) or (isinstance(col, dict) and _meta_says_pii(col))
        }),
        "models": sorted({n["name"] for m in manifests for n in model_nodes(m).values() if _meta_says_pii(n)}),
    }


def materialized_for_model(manifest: dict[str, Any], model_name: str) -> str | None:
    node = _node_by_name(manifest, model_name)
    return ((node or {}).get("config") or {}).get("materialized")
