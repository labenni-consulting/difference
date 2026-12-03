"""Primary key per model for the data diff, read from what the project already declares.

Order (same as the dbt Power User Compare panel):

1. ``meta.pr_impact_pk`` / ``parity_keys`` in ``pr_impact_config.yml`` — explicit override
2. model-level ``primary_key`` constraint
3. column-level ``primary_key`` constraints
4. a single-column ``unique`` test (first column in model order)
5. ``dbt_utils.unique_combination_of_columns``

Most of the project is covered by (2)–(5); the explicit override is only for the rare model
whose grain differs from its declared key.
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .manifest import model_nodes, node_meta

_PLAIN = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_$")


def _plain(name: Any) -> bool:
    return isinstance(name, str) and bool(name) and not name[0].isdigit() and set(name) <= _PLAIN


def _tests_by_node(manifest: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    idx: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for node in (manifest.get("nodes") or {}).values():
        if node.get("resource_type") == "test" and node.get("attached_node"):
            idx[node["attached_node"]].append(node)
    return idx


def detect_primary_key(node: dict[str, Any], tests: list[dict[str, Any]]) -> tuple[list[str], str] | None:
    for c in node.get("constraints") or []:
        if c.get("type") == "primary_key" and c.get("columns"):
            return list(c["columns"]), "model_constraint"
    columns = node.get("columns") or {}
    col_pk = [
        name for name, col in columns.items()
        if any(c.get("type") == "primary_key" for c in col.get("constraints") or [])
    ]
    if col_pk:
        return col_pk, "column_constraint"

    order = {name.lower(): i for i, name in enumerate(columns)}
    unique = sorted(
        (
            t["column_name"] for t in tests
            if (t.get("test_metadata") or {}).get("name") == "unique"
            and not (t.get("test_metadata") or {}).get("namespace")
            and _plain(t.get("column_name"))
        ),
        key=lambda n: (order.get(n.lower(), 1 << 30), n),
    )
    if unique:
        return [unique[0]], "unique_test"

    for t in tests:
        tm = t.get("test_metadata") or {}
        if tm.get("name") == "unique_combination_of_columns" and tm.get("namespace") == "dbt_utils":
            combo = (tm.get("kwargs") or {}).get("combination_of_columns")
            if isinstance(combo, list) and combo and all(isinstance(c, str) for c in combo):
                return list(combo), "unique_combination_test"
    return None


def key_resolver(manifest: dict[str, Any], cfg: dict[str, Any]):
    """Returns ``resolve(model) -> (key "a, b" or None, source or None)``."""
    tests = _tests_by_node(manifest)
    uid_by_name = {n.get("name"): uid for uid, n in model_nodes(manifest).items()}
    overrides = cfg.get("parity_keys") or {}

    def resolve(model: str) -> tuple[str | None, str | None]:
        explicit = node_meta(manifest, model).get("pr_impact_pk")
        if explicit:
            return str(explicit), "meta"
        if overrides.get(model):
            return str(overrides[model]), "config"
        uid = uid_by_name.get(model)
        found = detect_primary_key(manifest["nodes"][uid], tests.get(uid, [])) if uid else None
        if not found:
            return None, None
        return ", ".join(found[0]), found[1]

    return resolve
