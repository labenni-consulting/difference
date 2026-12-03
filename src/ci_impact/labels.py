"""Shared presentation constants for the CI-impact renderers.

Single source of truth for the labels/thresholds that both the PR-comment
markdown builder (Python) and the static page (client JS, via ``payload["labels"]``)
would otherwise hardcode separately and let drift.
"""
from __future__ import annotations

# Risk level → triage icon. Surfaced into the payload as labels.risk_icons so the
# page JS reads it from data instead of re-hardcoding the mapping.
RISK_ICONS: dict[str, str] = {"high": "🔴", "medium": "🟡", "low": "🟢"}

# A row-count delta above this fraction of the prod row count bumps risk.
ROW_DELTA_RISK_THRESHOLD: float = 0.10

# Tag that keeps a model out of DuckDB slim-CI (`--exclude tag:ci_exclude`).
CI_EXCLUDE_TAG = "ci_exclude"
CI_EXCLUDE_TITLE = f"{CI_EXCLUDE_TAG} — not built in slim-CI"
CI_EXCLUDE_INTRO_MD = (
    f"These **directly modified** models are tagged `{CI_EXCLUDE_TAG}`, so "
    f"slim-CI **does not build or test** them (too expensive for PR DuckDB). "
    "Practical effects:"
)
CI_EXCLUDE_EFFECTS_MD: tuple[str, ...] = (
    "Table statistics: `ci rows` will be `—`",
    "Docglow Data tab: **no PR-built sample rows** for these models "
    "(any samples are prod / absent)",
    "Correctness: rely on compile/contract review + the prod/nightly "
    "build after merge",
)
CI_EXCLUDE_BODY_PLAIN = (
    f"These modified models are tagged {CI_EXCLUDE_TAG}, so slim-CI skips "
    "building and testing them. ci rows stay blank; the docglow Data tab has "
    "no PR-built samples for them. Validate via compile/contract review and "
    "the prod/nightly build after merge."
)
CI_EXCLUDE_LIST_SUFFIX = f" — **`{CI_EXCLUDE_TAG}`** (skipped by slim-CI)"

# Incremental models keep history outside the lookback window. Slim-CI rebuilds
# from scratch, so it cannot prove prod history stayed consistent after a
# semantic column change — humans must confirm full-refresh / consumer asserts.
INCREMENTAL_GATE_KEY = "incremental_full_refresh"
INCREMENTAL_GATE_TITLE = "Incremental full-refresh gate"
INCREMENTAL_GATE_INTRO_MD = (
    "One or more **incremental** models changed in this PR. Slim-CI rebuilds "
    "them from scratch, so it **cannot** catch “prod still has pre-change "
    "history” failures (same column name/type, new meaning — e.g. SKU format). "
    "This gate is a checklist, not a merge blocker:"
)
INCREMENTAL_GATE_BODY_PLAIN = (
    "Incremental model(s) changed. Slim-CI rebuilds from scratch and cannot "
    "prove prod history stayed consistent after a semantic column change. "
    "Confirm whether stored values/meaning changed; if yes, plan "
    "--full-refresh <model>+ and consumer_quality asserts after deploy. "
    "See docs/dbt/15-consumer-quality-gates.md."
)

# Canonical section titles (used by the markdown builder; the page mirrors them
# in its static shell). Keeping them here makes "rename a section once" possible.
SECTION_TITLES: dict[str, str] = {
    "risk": "Risk",
    "what_changed": "What changed",
    "tests": "Checks",
    "contract": "Contract breaking changes",
    "exposures": "Power BI exposures affected",
    "removed": "Removed models",
    CI_EXCLUDE_TAG: CI_EXCLUDE_TITLE,
    INCREMENTAL_GATE_KEY: INCREMENTAL_GATE_TITLE,
}


def format_ci_exclude_sticky(names: list[str]) -> str:
    """One-line sticky-comment notice for docglow preview."""
    listed = ", ".join(f"`{n}`" for n in names)
    verb = "is" if len(names) == 1 else "are"
    return (
        f"**`{CI_EXCLUDE_TAG}` notice:** {listed} {verb} "
        "skipped by DuckDB slim-CI (too expensive for PR builds). "
        "The Data tab will **not** show PR-built sample rows for "
        "these models — validate after the prod/nightly build."
    )


def payload_labels() -> dict[str, object]:
    """The label bundle embedded in the payload for the client renderer."""
    return {
        "risk_icons": RISK_ICONS,
        "ci_exclude": {
            "tag": CI_EXCLUDE_TAG,
            "title": CI_EXCLUDE_TITLE,
            "badge": CI_EXCLUDE_TITLE,
            "body": CI_EXCLUDE_BODY_PLAIN,
        },
        "incremental_full_refresh": {
            "key": INCREMENTAL_GATE_KEY,
            "title": INCREMENTAL_GATE_TITLE,
            "badge": INCREMENTAL_GATE_TITLE,
            "body": INCREMENTAL_GATE_BODY_PLAIN,
        },
    }
