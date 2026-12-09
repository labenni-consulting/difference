"""docglow preview URL construction (HashRouter deep links)."""
from __future__ import annotations

import os
from typing import Any
from urllib.parse import quote, urlsplit

from .manifest import unique_id_for_model

# swa-vt-dp-docs hostnames (default build + per-PR preview environments).
# One SWA resource, path-routed SPAs on production only:
#   /           docglow (HashRouter SPA)
#   /ci/        CI impact dashboard
#   /elementary/ Elementary edr report (static HTML, not docglow root)
DOCGLOW_SWA_PROD_URL = os.environ.get("DOCGLOW_SWA_PROD_URL", "")
DOCGLOW_SWA_PR_URL_TEMPLATE = os.environ.get("DOCGLOW_SWA_PR_URL_TEMPLATE", "")


def docglow_preview_url(pr_number: str) -> str:
    return DOCGLOW_SWA_PR_URL_TEMPLATE.format(pr=pr_number).rstrip("/")


def docglow_base_url(cfg: dict[str, Any], pr_number: str | None = None) -> str:
    # Each PR deploys its docglow preview (incl. the /ci page) to its OWN named
    # SWA environment (pr<N>), so another PR's preview deploy can't clobber it.
    # Build the per-PR host from the template when a PR number is known; an
    # explicit DOCGLOW_BASE_URL env override still wins (local/manual deploys).
    env_override = os.environ.get("DOCGLOW_BASE_URL")
    if env_override:
        return env_override.rstrip("/")
    template = cfg.get("docglow_base_url_template")
    if template and pr_number:
        return template.format(pr=pr_number).rstrip("/")
    return cfg.get("docglow_base_url", DOCGLOW_SWA_PROD_URL).rstrip("/")


def ci_page_url(cfg: dict[str, Any], pr_number: str, base: str) -> str:
    """Link to the PR's CI impact page.

    ``ci_page_url_template`` (with ``{pr}``) points at a standalone page, such as
    a per-PR static site slot; without it the page is served under ``base``.
    """
    template = cfg.get("ci_page_url_template")
    if template and pr_number:
        return template.format(pr=pr_number).strip()
    return f"{base}/ci/overview?pr={pr_number}"


def ci_check_urls(
    cfg: dict[str, Any], pr_number: str, base_override: str | None = None
) -> tuple[str, str]:
    """(host base, overview URL) the verify scripts should check.

    An explicit ``base_override`` (--base-url) wins and keeps the old
    ``{base}/ci/overview`` shape. Otherwise the overview is the link the PR
    comment uses, and the other /ci routes are checked on that link's host.
    ``ci_page_url_template`` is therefore expected to put ``/ci/overview`` at the
    root of its host (``https://host/ci/overview?pr={pr}``), not under a path.
    """
    if base_override:
        base = base_override.rstrip("/")
        return base, f"{base}/ci/overview?pr={pr_number}"
    overview = ci_page_url(cfg, pr_number, docglow_preview_url(pr_number))
    parts = urlsplit(overview)
    if cfg.get("ci_page_url_template") and parts.scheme and parts.netloc:
        return f"{parts.scheme}://{parts.netloc}", overview
    return docglow_preview_url(pr_number), overview


def _hash_route_url(base: str, route: str) -> str:
    path = route if route.startswith("/") else f"/{route}"
    return f"{base}/#{path}"


def _preview_entry_url(base: str, route: str) -> str:
    """Auth-safe entry for PR preview SWA — route in query, not fragment."""
    path = route if route.startswith("/") else f"/{route}"
    return f"{base}/redirect.html?to={quote(path, safe='')}"


def _route_url(base: str, route: str, pr_number: str | None) -> str:
    return _hash_route_url(base, route)


def model_docglow_urls(
    cfg: dict[str, Any],
    manifest: dict[str, Any],
    model_name: str,
    pr_number: str | None = None,
) -> dict[str, str]:
    base = docglow_base_url(cfg, pr_number)
    uid = unique_id_for_model(manifest, model_name)
    if not uid:
        return {}
    enc = quote(uid, safe="")
    return {
        "overview": _route_url(base, f"/model/{enc}", pr_number),
        "lineage": _route_url(base, f"/model/{enc}/lineage", pr_number),
        "sql": _route_url(base, f"/model/{enc}/sql", pr_number),
    }


def lineage_subgraph_url(
    cfg: dict[str, Any],
    manifest: dict[str, Any],
    dag_models: set[str],
    pr_number: str | None = None,
) -> str:
    base = docglow_base_url(cfg, pr_number)
    depth = int(cfg.get("docglow_lineage_depth", 3))
    pin_uids = [
        uid
        for name in sorted(dag_models)
        if (uid := unique_id_for_model(manifest, name))
    ]
    pins_param = ",".join(quote(uid, safe="") for uid in pin_uids[:24])
    route = f"/lineage?pins={pins_param}&depth={depth}&dir=both"
    return _route_url(base, route, pr_number)
