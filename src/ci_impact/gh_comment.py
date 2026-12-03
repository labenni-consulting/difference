"""Shared GitHub issue/PR comment helpers (list with Link pagination + upsert/delete)."""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from typing import Any

_LINK_NEXT = re.compile(r'<([^>]+)>;\s*rel="next"', re.IGNORECASE)


def _headers(token: str, user_agent: str, *, content_json: bool = False) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": user_agent,
    }
    if content_json:
        headers["Content-Type"] = "application/json"
    return headers


def list_paginated(
    url: str,
    token: str,
    *,
    user_agent: str = "vt-dbt-ci",
) -> list[dict[str, Any]]:
    """GET a list endpoint to exhaustion, following ``Link rel=next``.

    The default page size is 30, so any caller that stops at the first page
    quietly gets a truncated answer on a busy PR — a sticky comment posted
    twice, or a removed file the gate never sees.
    """
    next_url: str | None = url
    headers = _headers(token, user_agent)
    out: list[dict[str, Any]] = []
    while next_url:
        req = urllib.request.Request(next_url, headers=headers)
        with urllib.request.urlopen(req, timeout=30) as resp:
            page = json.loads(resp.read().decode())
            if isinstance(page, list):
                out.extend(page)
            link = resp.headers.get("Link") or resp.headers.get("link") or ""
            match = _LINK_NEXT.search(link)
            next_url = match.group(1) if match else None
    return out


def list_issue_comments(
    repo: str,
    issue: str,
    token: str,
    *,
    user_agent: str = "vt-dbt-ci",
    per_page: int = 100,
) -> list[dict[str, Any]]:
    """Return all issue/PR comments, following Link rel=next pages."""
    return list_paginated(
        f"https://api.github.com/repos/{repo}/issues/{issue}/comments?per_page={per_page}",
        token,
        user_agent=user_agent,
    )


def upsert_issue_comment(
    repo: str,
    issue: str,
    body: str,
    token: str,
    marker: str,
    *,
    user_agent: str = "vt-dbt-ci",
) -> None:
    """Create or PATCH the sticky comment identified by ``marker``."""
    comments = list_issue_comments(repo, issue, token, user_agent=user_agent)
    existing = next((c for c in comments if marker in (c.get("body") or "")), None)
    payload = json.dumps({"body": body}).encode()
    headers = _headers(token, user_agent, content_json=True)

    if existing:
        url = f"https://api.github.com/repos/{repo}/issues/comments/{existing['id']}"
        method = "PATCH"
        ok_statuses = (200,)
    else:
        url = f"https://api.github.com/repos/{repo}/issues/{issue}/comments"
        method = "POST"
        ok_statuses = (200, 201)

    req = urllib.request.Request(url, data=payload, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as resp:
        if resp.status not in ok_statuses:
            raise RuntimeError(f"comment {method} failed: {resp.status}")


def delete_issue_comment_by_marker(
    repo: str,
    issue: str,
    token: str,
    marker: str,
    *,
    user_agent: str = "vt-dbt-ci",
) -> bool:
    """Delete the sticky comment with ``marker`` if present. Return True if deleted."""
    comments = list_issue_comments(repo, issue, token, user_agent=user_agent)
    existing = next((c for c in comments if marker in (c.get("body") or "")), None)
    if not existing:
        return False
    url = f"https://api.github.com/repos/{repo}/issues/comments/{existing['id']}"
    req = urllib.request.Request(
        url,
        method="DELETE",
        headers=_headers(token, user_agent),
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            if resp.status not in (200, 204):
                raise RuntimeError(f"comment DELETE failed: {resp.status}")
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return True
