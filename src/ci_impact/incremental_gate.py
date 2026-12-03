"""Incremental full-refresh gate for slim-CI impact comments.

When a PR modifies an ``incremental`` / ``microbatch`` model, slim-CI rebuilds
that model from scratch in DuckDB — so it cannot reproduce “prod still has
pre-change history” failures (e.g. ACA ``sku`` format change on ``int_web_order_line``
while older rows stay hyphenated). This module surfaces a human checklist on
the sticky PR comment and CI impact page; it does **not** block merge.
"""
from __future__ import annotations

from typing import Any

# Materializations that keep history outside the lookback window.
INCREMENTAL_MATERIALIZATIONS = frozenset({"incremental", "microbatch"})

# Tags / naming used by consumer-facing exports (vt-api, vt-exports, …).
# Extend when a new consumer export package lands.
CONSUMER_EXPORT_TAGS = frozenset(
    {
        "xsarus",
        "needl",
        "saleplanner",
        "thunderstock",
        "internal",
    }
)


def is_consumer_export(model: dict[str, Any]) -> bool:
    """True when a model is (or looks like) an external-consumer export.

    Discovery order: ``meta.consumers`` (preferred, documented), then ``exp_``
    prefix, then package tags in ``CONSUMER_EXPORT_TAGS``.
    """
    consumers = model.get("consumers") or []
    if consumers:
        return True
    name = model.get("name") or ""
    tags = set(model.get("tags") or [])
    if name.startswith("exp_"):
        return True
    return bool(tags & CONSUMER_EXPORT_TAGS)


def build_incremental_full_refresh_gate(
    models_payload: list[dict[str, Any]],
    *,
    impact_models: set[str] | list[str] | None = None,
    exposures: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the gate payload block (always present; ``triggered`` may be false)."""
    impact = set(impact_models or [])
    incremental_modified = sorted(
        m["name"]
        for m in models_payload
        if m.get("modified")
        and (m.get("materialized") or "") in INCREMENTAL_MATERIALIZATIONS
    )
    consumer_downstream = sorted(
        m["name"]
        for m in models_payload
        if is_consumer_export(m)
        and (m["name"] in impact or m.get("modified"))
    )
    exposure_labels = sorted(
        {
            str(e.get("label") or e.get("name"))
            for e in (exposures or [])
            if e.get("label") or e.get("name")
        }
    )
    checklist = [
        (
            "Confirm whether stored column **values/meaning** changed "
            "(keys, sku format, grain) — not only lookback / filters / comments"
        ),
        (
            "If yes: `dbt run --full-refresh -s <incremental_model>+` "
            "and rebuild listed consumer exports"
        ),
        (
            "Confirm `consumer_quality` asserts cover the change (or add one) — "
            "see `docs/dbt/15-consumer-quality-gates.md`"
        ),
    ]
    return {
        "triggered": bool(incremental_modified),
        "incremental_modified": incremental_modified,
        "consumer_downstream": consumer_downstream,
        "exposures": exposure_labels,
        "checklist": checklist,
    }
