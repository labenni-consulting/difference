"""DOM-level assertions for deployed CI impact pages (post-JS render)."""
from __future__ import annotations

from pathlib import Path
from typing import Any


def _downstream_models(payload: dict) -> list[str]:
    impact = set(payload.get("impact_models") or [])
    modified = set(payload.get("modified") or [])
    return sorted(impact - modified)


def _edge_models(payload: dict) -> list[dict[str, Any]]:
    return [
        m
        for m in payload.get("models") or []
        if (m.get("column_edges") or [])
    ]


def _lineage_models(payload: dict) -> list[dict[str, Any]]:
    dag = set(payload.get("dag_models") or [])
    return [m for m in payload.get("models") or [] if m.get("name") in dag]


def _check_text_contains(text: str, needle: str, label: str, errors: list[str]) -> bool:
    if needle not in text:
        errors.append(f"{label}: missing {needle!r}")
        return False
    return True


def verify_deployed_dom(
    *,
    base_url: str,
    pr: str,
    payload: dict,
    auth_state_path: Path | None = None,
    overview_url: str | None = None,
) -> list[str]:
    """Visit each /ci/* tab with Playwright and assert rendered text matches payload."""
    from playwright.sync_api import sync_playwright

    from docglow_auth import AUTH_STATE_PATH, load_auth_state_path

    state_path = auth_state_path or load_auth_state_path()
    base = base_url.rstrip("/")
    errors: list[str] = []
    checks: list[tuple[str, bool, str]] = []

    def ok(label: str, cond: bool, detail: str = "") -> None:
        checks.append((label, cond, detail))
        if not cond:
            errors.append(f"{label}" + (f" — {detail}" if detail else ""))

    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome", headless=True)
        context = browser.new_context(storage_state=str(state_path))
        page = context.new_page()
        try:
            # --- overview ---
            overview_url = overview_url or f"{base}/ci/overview?pr={pr}"
            page.goto(overview_url, wait_until="domcontentloaded", timeout=120_000)
            if "login.microsoftonline.com" in page.url or "/.auth/login" in page.url:
                browser.close()
                return ["auth: redirected to login — re-run just docglow-save-auth"]

            page.wait_for_selector("#ci-impact-data", state="attached", timeout=60_000)
            page.wait_for_selector("#overview-results table", state="attached", timeout=30_000)

            header = page.locator("header").inner_text()
            ok("overview.header.pr", f"PR {pr}" in header, header[:80])
            schema = payload.get("ci_schema_prefix", "")
            ok("overview.header.schema", schema in header, schema)
            generated = (payload.get("generated_at") or "")[:10]
            ok("overview.header.generated_date", generated in header, generated)
            ok("overview.kpis", page.locator("#overview-kpis").inner_text().strip() != "")

            results_text = page.locator("#overview-results").inner_text()
            impact = set(payload.get("impact_models") or []) | set(payload.get("modified") or [])
            for model in sorted(impact):
                ok(f"overview.result.{model}", model in results_text)
            ok("overview.verdict", page.locator("#risk-banner").inner_text().strip() != "")
            ok("overview.sidebar", page.locator("#diff-tree .sidenode").count() >= len(impact))

            ok(
                "overview.tab.active",
                "active" in (page.locator('nav.tabs a[data-tab="overview"]').get_attribute("class") or ""),
            )

            # --- lineage ---
            page.goto(f"{base}/ci/lineage?pr={pr}", wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_selector("[data-testid=lineage-graph] svg", state="attached", timeout=30_000)
            ok("lineage.graph", page.locator(".lin-node").count() >= len(_lineage_models(payload)))
            lineage_text = page.locator("section#lineage").inner_text()
            ok("lineage.tab.active", "active" in (page.locator('nav.tabs a[data-tab="lineage"]').get_attribute("class") or ""))
            modified_set = set(payload.get("modified") or [])
            impact_set = set(payload.get("impact_models") or [])
            for model in _lineage_models(payload):
                name = model["name"]
                ok(f"lineage.model.{name}", name in lineage_text)
                if name in modified_set:
                    ok(f"lineage.role.{name}", "modified" in lineage_text)
                elif name in impact_set:
                    ok(f"lineage.role.{name}", "downstream" in lineage_text)
                dg = model.get("docglow") or {}
                if dg.get("lineage"):
                    ok(f"lineage.link.{name}", "lineage" in lineage_text)

            # --- columns ---
            page.goto(f"{base}/ci/columns?pr={pr}", wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_selector("#columns-root", state="attached", timeout=30_000)
            columns_text = page.locator("details#columns").text_content() or ""
            ok("columns.folded_into_diff", "active" in (page.locator('nav.tabs a[data-tab="diff"]').get_attribute("class") or ""))
            edge_models = [
                m for m in _edge_models(payload)
                if (m.get("column_changes") or {}).get("added") or (m.get("column_changes") or {}).get("removed")
            ]
            if edge_models:
                for model in edge_models:
                    name = model["name"]
                    edges = model.get("column_edges") or []
                    ok(f"columns.model.{name}", name in columns_text)
                    for edge in edges[:3]:
                        col = edge.get("output_column")
                        if col:
                            ok(f"columns.{name}.{col}", col in columns_text)
            else:
                dd_on = bool((payload.get("datadiff") or {}).get("enabled"))
                ok(
                    "columns.empty",
                    page.locator("details#columns").is_hidden() if dd_on else page.locator("#columns-empty").is_visible(),
                )

            # tab nav labels
            nav_text = page.locator("nav.tabs").inner_text()
            for tab in ("Overview", "Data diff", "Lineage"):
                ok(f"nav.{tab}", tab in nav_text)

        finally:
            page.close()
            context.close()
            browser.close()

    verify_deployed_dom.last_checks = checks  # type: ignore[attr-defined]
    return errors


def format_check_report(checks: list[tuple[str, bool, str]]) -> str:
    lines = []
    for label, passed, detail in checks:
        mark = "PASS" if passed else "FAIL"
        suffix = f" — {detail}" if detail and not passed else ""
        lines.append(f"  [{mark}] {label}{suffix}")
    return "\n".join(lines)
