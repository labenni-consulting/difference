#!/usr/bin/env python3
"""Verify CI impact preview: SWA env (az), route smoke (curl), payload + HTML assertions.

The preview SWA is Azure AD gated — unauthenticated curl gets 302 to /.auth/login/aad.
Use --browser (saved Playwright session from `just docglow-save-auth`) or --cookie to
fetch live HTML and compare embedded ci-impact-data JSON against ADLS.

Usage:
  python scripts/ci/verify_ci_impact_preview.py --pr 483
  python scripts/ci/verify_ci_impact_preview.py --pr 483 --browser
  just ci-impact-verify 483 --browser
  just docglow-save-auth   # one-time AAD login (~24h)
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from html.parser import HTMLParser
from pathlib import Path

from .payload import load_config
from .urls import ci_check_urls

ROOT = Path(os.environ.get("CI_IMPACT_ROOT") or Path.cwd())
SWA_NAME = os.environ.get("CI_IMPACT_SWA_NAME", "")
SWA_RG = os.environ.get("CI_IMPACT_SWA_RG", "")


class _ImpactDataExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._capture = False
        self._chunks: list[str] = []
        self.payload: dict | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "script":
            return
        attr_map = dict(attrs)
        if attr_map.get("id") == "ci-impact-data" and attr_map.get("type") == "application/json":
            self._capture = True
            self._chunks = []

    def handle_data(self, data: str) -> None:
        if self._capture:
            self._chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self._capture:
            self._capture = False
            raw = "".join(self._chunks).strip()
            if raw:
                self.payload = json.loads(raw)


def _azure_env() -> dict[str, str]:
    env = dict(__import__("os").environ)
    env.setdefault("AZURE_CONFIG_DIR", str(Path.home() / ".azure-vt"))
    return env


def _az_json(args: list[str]) -> dict | list | None:
    result = subprocess.run(
        ["az", *args, "-o", "json"],
        capture_output=True,
        text=True,
        env=_azure_env(),
    )
    if result.returncode != 0:
        print(f"az {' '.join(args)} failed:\n{result.stderr.strip()}", file=sys.stderr)
        return None
    if not result.stdout.strip():
        return None
    return json.loads(result.stdout)


def swa_environment_status(pr: str) -> dict | None:
    env_name = f"pr{pr}"
    rows = _az_json(
        [
            "staticwebapp",
            "environment",
            "list",
            "--name",
            SWA_NAME,
            "--resource-group",
            SWA_RG,
        ]
    )
    if not isinstance(rows, list):
        return None
    for row in rows:
        if row.get("name") == env_name:
            return row
    return None


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def curl_request(
    url: str,
    method: str = "GET",
    cookie: str | None = None,
    *,
    follow_redirects: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    headers: dict[str, str] = {"User-Agent": "vt-ci-impact-verify/1.0"}
    if cookie:
        headers["Cookie"] = cookie.removeprefix("Cookie:").strip()
    req = urllib.request.Request(url, method=method, headers=headers)
    opener = urllib.request.build_opener() if follow_redirects else _NO_REDIRECT_OPENER
    try:
        with opener.open(req, timeout=60) as resp:
            body = resp.read()
            return resp.status, dict(resp.headers), body
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


def curl_head(url: str, cookie: str | None = None) -> tuple[int, dict[str, str]]:
    status, headers, _body = curl_request(url, method="HEAD", cookie=cookie)
    return status, headers


def extract_payload_from_html(html: str) -> dict | None:
    parser = _ImpactDataExtractor()
    parser.feed(html)
    return parser.payload


def download_adls_json(pr: str, dest: Path) -> bool:
    result = subprocess.run(
        ["bash", str(ROOT / "scripts/ci/download_ci_impact_json.sh"), pr, str(dest)],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env=_azure_env(),
    )
    if result.returncode != 0:
        print(result.stdout)
        print(result.stderr, file=sys.stderr)
        return False
    print(result.stdout.strip())
    return dest.exists()


def render_expected_html(payload: dict) -> str:
    from .render import render_page  # noqa: WPS433

    return render_page(payload)


def assert_html_structure(html: str, payload: dict, *, label: str) -> list[str]:
    errors: list[str] = []
    if "ci-impact-data" not in html:
        errors.append(f"{label}: missing ci-impact-data script block")
    if "/ci/overview" not in html:
        errors.append(f"{label}: missing /ci/overview tab link")
    if "/ci/diff" not in html:
        errors.append(f"{label}: missing /ci/diff tab link")
    for model in payload.get("modified") or []:
        if model not in html:
            errors.append(f"{label}: modified model {model!r} not in HTML")
    embedded = extract_payload_from_html(html)
    if embedded is None:
        errors.append(f"{label}: could not parse embedded JSON payload")
    elif embedded.get("pr_number") != payload.get("pr_number"):
        errors.append(
            f"{label}: pr_number mismatch embedded={embedded.get('pr_number')} "
            f"expected={payload.get('pr_number')}"
        )
    return errors


def compare_payloads(live: dict, expected: dict) -> list[str]:
    diffs: list[str] = []

    def _check(key: str) -> None:
        if live.get(key) != expected.get(key):
            diffs.append(f"{key}: live={live.get(key)!r} expected={expected.get(key)!r}")

    _check("generated_at")
    _check("modified")
    _check("impact_models")
    live_stats = {r["model"]: r for r in live.get("row_stats") or [] if "model" in r}
    exp_stats = {r["model"]: r for r in expected.get("row_stats") or [] if "model" in r}
    for model, exp_row in exp_stats.items():
        live_row = live_stats.get(model)
        if not live_row:
            diffs.append(f"row_stats missing model {model!r} in live HTML")
            continue
        if live_row.get("ci_rows") != exp_row.get("ci_rows"):
            diffs.append(
                f"row_stats[{model}].ci_rows: live={live_row.get('ci_rows')} "
                f"expected={exp_row.get('ci_rows')}"
            )
    return diffs


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True)
    parser.add_argument(
        "--base-url",
        help="Preview SWA base URL (default: gray-bush pr<N> host)",
    )
    parser.add_argument(
        "--browser",
        action="store_true",
        help="Fetch live HTML via saved docglow Playwright session (just docglow-save-auth)",
    )
    parser.add_argument(
        "--cookie",
        help="Browser Cookie header value for authenticated fetch (optional)",
    )
    parser.add_argument(
        "--json-path",
        type=Path,
        help="Use local ci_impact.json instead of ADLS download",
    )
    parser.add_argument(
        "--write-html",
        type=Path,
        help="Write locally rendered expected HTML to this path",
    )
    args = parser.parse_args()

    pr = args.pr
    base, overview_url = ci_check_urls(load_config(), pr, args.base_url)
    failures = 0

    if args.browser:
        auth_path = Path.home() / ".config" / "vt-docglow" / "auth_state.json"
        if not auth_path.exists():
            print(
                "ERROR: --browser requires saved docglow auth.\n"
                "  Run:  just docglow-save-auth\n"
                "  Log in in the browser tab the script opens, then re-run this command.",
                file=sys.stderr,
            )
            return 1

    print("=== SWA preview environment (az) ===")
    env_row = swa_environment_status(pr)
    if env_row:
        print(
            f"  name={env_row.get('name')} status={env_row.get('status')} "
            f"hostname={env_row.get('hostname')} "
            f"lastUpdated={env_row.get('lastUpdatedOn') or env_row.get('lastUpdatedOn')}"
        )
    else:
        print("  WARNING: could not read preview environment via az", file=sys.stderr)
        print(
            "  (informational only — re-auth: AZURE_CONFIG_DIR=~/.azure-vt az login)",
            file=sys.stderr,
        )

    routes = ["overview", "diff", "lineage", "columns"]
    print("\n=== Route smoke (HEAD, unauthenticated) ===")
    print("  require 302 → /.auth/login/aad (must NOT return 200 HTML). FAIL: 404 or 200.")
    route_ok = True
    for route in routes:
        url = f"{base}/ci/{route}?pr={pr}"
        status, headers = curl_head(url)
        loc = headers.get("Location") or headers.get("location") or ""
        ctype = (headers.get("Content-Type") or headers.get("content-type") or "").lower()
        ok = status in (301, 302) and ".auth/login" in loc
        if status == 404:
            ok = False
        if status == 200 and "text/html" in ctype:
            ok = False
        mark = "OK" if ok else "FAIL"
        print(f"  [{mark}] {status} {url}")
        if not ok:
            print(f"        location: {loc or '(none)'} content-type: {ctype or '(none)'}")
            failures += 1
            route_ok = False

    live_html: str | None = None
    if route_ok and args.browser:
        print("\n=== Live deployed HTML (Playwright --browser) ===")
        try:
            from docglow_auth import fetch_html  # noqa: WPS433

            live_html = fetch_html(overview_url)
            print(f"  fetched {len(live_html)} bytes")
        except FileNotFoundError as exc:
            print(f"  FAIL {exc}", file=sys.stderr)
            failures += 1
        except Exception as exc:
            print(f"  FAIL browser fetch: {exc}", file=sys.stderr)
            failures += 1
    elif route_ok and args.cookie:
        status, headers, body = curl_request(
            overview_url, cookie=args.cookie, follow_redirects=True
        )
        ctype = (headers.get("Content-Type") or headers.get("content-type") or "").lower()
        if status == 200 and body and "text/html" in ctype:
            live_html = body.decode("utf-8", errors="replace")
            print(f"\n=== Live deployed HTML (authenticated GET) ===")
            print(f"  fetched {len(live_html)} bytes")
        else:
            print(f"\n=== Live HTML ===")
            print(f"  FAIL authenticated fetch: HTTP {status}")
            failures += 1
    elif not args.browser and args.cookie is None:
        print("\n=== Live HTML ===")
        print(
            "  skipped — unauthenticated (expected 302). "
            "Use --browser (after just docglow-save-auth) or --cookie."
        )

    json_path = args.json_path or Path(f"/tmp/ci_impact_pr_{pr}.json")
    print("\n=== ADLS payload ===")
    if args.json_path:
        if not json_path.exists():
            print(f"ERROR: --json-path {json_path} missing", file=sys.stderr)
            return 1
    elif not download_adls_json(pr, json_path):
        cached = Path(f"/tmp/ci_impact_pr_{pr}.json")
        if cached.exists():
            print(
                f"  WARNING: ADLS download failed; using cached {cached}",
                file=sys.stderr,
            )
            json_path = cached
        else:
            print("ERROR: could not download ci_impact.json", file=sys.stderr)
            return 1

    payload = json.loads(json_path.read_text())
    print(f"  pr={payload.get('pr_number')} generated_at={payload.get('generated_at')}")
    print(f"  modified={payload.get('modified')}")

    print("\n=== Local render assertions ===")
    expected_html = render_expected_html(payload)
    if args.write_html:
        args.write_html.parent.mkdir(parents=True, exist_ok=True)
        args.write_html.write_text(expected_html)
        print(f"  wrote {args.write_html}")

    expected_errors = assert_html_structure(expected_html, payload, label="expected")
    for err in expected_errors:
        print(f"  FAIL {err}")
        failures += 1
    if not expected_errors:
        print("  OK expected HTML structure")

    if live_html:
        live_path = Path(f"/tmp/ci_impact_live_pr_{pr}.html")
        live_path.write_text(live_html)
        print(f"  saved {live_path}")

        for err in assert_html_structure(live_html, payload, label="live"):
            print(f"  FAIL {err}")
            failures += 1

        live_payload = extract_payload_from_html(live_html)
        if live_payload:
            diffs = compare_payloads(live_payload, payload)
            for diff in diffs:
                print(f"  DIFF {diff}")
                failures += 1
            if not diffs:
                print("  OK live embedded JSON matches ADLS payload")
            print(f"  live generated_at={live_payload.get('generated_at')}")
            print(f"  live modified={live_payload.get('modified')}")

        if args.browser:
            print("\n=== Live DOM content (all tabs) ===")
            try:
                from .dom_verify import (  # noqa: WPS433
                    format_check_report,
                    verify_deployed_dom,
                )

                dom_errors = verify_deployed_dom(
                    base_url=base, pr=pr, payload=payload, overview_url=overview_url
                )
                checks = getattr(verify_deployed_dom, "last_checks", [])
                print(format_check_report(checks))
                passed = sum(1 for _l, p, _d in checks if p)
                print(f"  {passed}/{len(checks)} DOM checks passed")
                for err in dom_errors:
                    print(f"  FAIL {err}")
                    failures += 1
                if not dom_errors:
                    print("  OK all expected values/text visible on deployed preview")
            except Exception as exc:
                print(f"  FAIL DOM verify: {exc}", file=sys.stderr)
                failures += 1
    elif not args.browser and not args.cookie:
        print("\n=== Live HTML comparison ===")
        print("  skipped — use --browser or --cookie for live deployed HTML")

    print(f"\n=== Result: {'PASS' if failures == 0 else f'{failures} failure(s)'} ===")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
