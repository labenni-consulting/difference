"""Sort what the impact report found into "your PR did this" and "this is noise".

Runs when the page, the PR comment or the index summary is built (always on a copy, the stored payload stays raw), so a payload made by an older engine gets the same
verdicts. Three things:

- **cause** per diffed model: a downstream model whose changed parents all kept their
  data (only a new column, or nothing on the rows both sides have) did not change
  because of the PR. On a partial CI build its difference comes from the build holding
  part of the data (aggregates over an incomplete window).
- **check buckets**: a ``warn`` is not a failure, a check without a status did not run,
  and a row-count or recency check cannot pass on a sampled build.
- **risk**: recomputed from those, so neither noise raises the level.
"""
from __future__ import annotations

import re
from typing import Any

from .datadiff import SKIP_NO_PARENT_CHANGED, SKIP_PARENT_ONLY_ADDED_COLUMNS
from .payload import risk_verdict

_VALUE_STATUSES = {"new", "error", "no_key"}
# Checks that measure the size or freshness of a whole table: a sampled build fails them by design.
_PARTIAL_ONLY = re.compile(r"(expect_table_row_count|row_count_to_be|recency|expect_row_count|equal_rowcount)", re.I)


def has_value_change(m: dict[str, Any]) -> bool:
    """Did rows or values move (not only a new or dropped column)?"""
    if m.get("status") in _VALUE_STATUSES or m.get("dup_keys"):
        return True
    if m.get("matched_by") == "row" and m.get("sampled"):
        return True  # key-less on a hash sample: an unsampled change would read as equal
    return bool(m.get("rows_changed") or m.get("rows_added") or m.get("rows_removed")
                or any(c.get("status") in ("changed", "removed") for c in m.get("columns") or []))


def only_row_differences(m: dict[str, Any]) -> bool:
    """Differs only in rows or columns it shares, not because it failed to build, is new, or has no usable key."""
    return (has_value_change(m) and m.get("status") not in _VALUE_STATUSES and not m.get("dup_keys")
            and not any(c.get("status") == "removed" for c in m.get("columns") or []))


def is_partial(payload: dict[str, Any]) -> bool:
    """Does the CI build hold only part of the data? One answer for the causes, the checks and the risk."""
    dd = payload.get("datadiff") or {}
    return bool(dd.get("ci_partial")) or bool(payload.get("ci_sample")) or any(
        (m.get("rows_prod_only") or 0) > 0 for m in dd.get("models") or [])


def annotate_causes(datadiff: dict[str, Any], partial: bool | None = None) -> None:
    """Set ``cause`` on every diffed model: ``pr`` or ``not_pr`` (with ``cause_note``)."""
    models = datadiff.get("models") or []
    by = {m["model"]: m for m in models}
    if partial is None:
        partial = is_partial({"datadiff": datadiff})
    datadiff["partial"] = partial
    for m in models:  # topological order: parents first
        if m.get("origin") != "inherited":
            m["cause"] = "pr"
            continue
        parents = [by[p] for p in m.get("inherited_from") or [] if p in by]
        from_pr = [p for p in parents if p.get("cause") == "pr" and has_value_change(p)]
        if parents and not from_pr and only_row_differences(m):
            m["cause"] = "not_pr"
            names = ", ".join(p["model"] for p in parents)
            m["cause_note"] = (
                f"Not from this PR: {names} kept {'its' if len(parents) == 1 else 'their'} data on the rows both sides have. "
                + ("The difference comes from the CI build holding only part of the data (totals over an incomplete period)."
                   if partial else "The difference comes from newer source data or a non-deterministic model.")
            )
        else:
            m["cause"] = "pr"


def classify_tests(tests: dict[str, Any], partial: bool) -> None:
    """Split check results into failed / warn / not run / partial-build-only; ``failed`` counts real failures."""
    items = tests.get("tests") or []
    if not tests.get("have_status") or not items:
        return
    buckets = {"passed": 0, "failed": 0, "warn": 0, "not_run": 0, "partial_only": 0}
    for t in items:
        st = (t.get("status") or "").lower()
        if st in ("pass", "success"):
            kind = "passed"
        elif st in ("fail", "warn") and partial and _PARTIAL_ONLY.search(t.get("name") or ""):
            kind = "partial_only"
        elif st in ("fail", "error"):
            kind = "failed"
        elif st == "warn":
            kind = "warn"
        else:
            kind = "not_run"
        t["bucket"] = kind
        buckets[kind] += 1
    tests.update(buckets)


def affected_exposures(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Mark each exposure with whether a model it reads had its data changed by the PR."""
    dd = payload.get("datadiff") or {}
    exposures = payload.get("exposures") or []
    if not dd.get("enabled"):
        return exposures
    by = {m["model"]: m for m in dd.get("models") or []}
    # A model the comparison skipped because its parents kept their data is unchanged; one that is
    # missing from the comparison altogether (too big, excluded, not compared) may have changed.
    identical = {s["model"] for s in dd.get("skipped") or []
                 if s.get("reason") in (SKIP_NO_PARENT_CHANGED, SKIP_PARENT_ONLY_ADDED_COLUMNS)}
    breaking = {m["name"] for m in payload.get("models") or []
                if (m.get("contract_changes") or {}).get("breaking")}
    for x in exposures:
        hit = [n for n in x.get("triggered_by") or []
               if n in breaking or (n in by and by[n].get("cause") == "pr" and has_value_change(by[n]))
               or (n not in by and n not in identical)]
        x["data_changed_by"] = hit
    return [x for x in exposures if x.get("data_changed_by")]


def triage(payload: dict[str, Any]) -> dict[str, Any]:
    """Annotate the payload in place (and return it)."""
    dd = payload.get("datadiff") or {}
    partial = is_partial(payload)
    if dd.get("enabled"):
        annotate_causes(dd, partial)
    tests = payload.get("tests") or {}
    classify_tests(tests, partial)
    touched = affected_exposures(payload)
    if payload.get("models") is not None and "risk" in payload:
        payload["risk"] = risk_verdict(
            models_payload=payload.get("models") or [],
            tests_payload=tests,
            removed=payload.get("removed_models") or [],
            exposures=touched,
            untested_new=payload.get("untested_new_columns") or [],
            row_stats=[] if partial else payload.get("row_stats") or [],
            incremental_gate=payload.get("incremental_full_refresh_gate"),
        )
    return payload
