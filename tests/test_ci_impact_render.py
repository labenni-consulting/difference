"""The static page renders well-formed HTML with every section anchor present."""
from __future__ import annotations

import json
from html.parser import HTMLParser
from pathlib import Path

from ci_impact import render as R

FIX = Path(__file__).parent / "fixtures"

# Anchor ids the client JS populates — one per major section. If a section is
# renamed/removed the render test fails, flagging the contract break.
ANCHORS = (
    "risk-banner", "ci-exclude-banner", "overview-kpis", "overview-results", "contract-card",
    "exposures-card", "removed-card", "what-changed-root", "tests-root",
    "diff-tree", "diff-main", "lineage-card",
    "columns-root",
)


def test_render_is_wellformed_html():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    out = R.render_page(payload)
    HTMLParser().feed(out)  # raises on malformed markup


def test_render_contains_all_section_anchors():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    out = R.render_page(payload)
    for anchor in ANCHORS:
        assert f'id="{anchor}"' in out, anchor


def test_render_inlines_externalized_assets():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    out = R.render_page(payload)
    # CSS + JS are inlined from scripts/ci/assets/* (single self-contained file).
    assert "<style>" in out and ":root {" in out
    assert "const TAB_PATHS" in out


def test_short_worktree_formats_local_and_ci_paths():
    assert R.short_worktree("/Users/x/Documents/clients/vantilburg/vt-dbt") == "vt-dbt"
    assert (
        R.short_worktree("/Users/x/Documents/clients/vantilburg/vt-dbt-worktrees/feat-foo")
        == "vt-dbt-worktrees/feat-foo"
    )
    assert (
        R.short_worktree("/Users/x/vt-dbt/.claude/worktrees/branch-1")
        == "vt-dbt/.claude/worktrees/branch-1"
    )
    assert R.short_worktree("slim-ci") == "slim-ci"
    assert R.short_worktree("") == "—"
    assert R.short_worktree(None) == "—"


def test_render_always_states_worktree_branch_and_commit_in_sidebar_header():
    # Legacy payload without worktree/branch still renders all three rows explicitly.
    legacy = json.loads((FIX / "payload_sample.json").read_text())
    legacy.pop("worktree", None)
    legacy.pop("branch", None)
    out_legacy = R.render_page(legacy)
    assert 'data-testid="git-state"' in out_legacy
    assert "<dt>worktree</dt><dd><code>—</code></dd>" in out_legacy
    assert "<dt>branch</dt><dd><code>—</code></dd>" in out_legacy
    assert "<dt>commit</dt><dd><code>2289a759e</code></dd>" in out_legacy

    # Populated payload shows compact worktree (with full path tooltip), branch, and commit.
    populated = dict(
        legacy,
        worktree="/Users/lasse/Documents/clients/vantilburg/vt-dbt-worktrees/feat-theme",
        branch="feat/theme",
        commit_sha="785509b06",
    )
    out = R.render_page(populated)
    assert (
        '<dt>worktree</dt><dd title="/Users/lasse/Documents/clients/vantilburg/vt-dbt-worktrees/feat-theme">'
        "<code>vt-dbt-worktrees/feat-theme</code></dd>"
    ) in out
    assert "<dt>branch</dt><dd><code>feat/theme</code></dd>" in out
    assert "<dt>commit</dt><dd><code>785509b06</code></dd>" in out


def test_render_keeps_dark_theme():
    payload = json.loads((FIX / "payload_sample.json").read_text())
    out = R.render_page(payload)
    assert '<meta name="color-scheme" content="light dark"' in out, "color-scheme meta missing: browsers will auto-darken the page"
    assert "prefers-color-scheme: dark" in out, "dark theme CSS block missing"
