#!/usr/bin/env python3
"""Download PR impact report from ADLS and upsert a GitHub PR comment."""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from azure.core.exceptions import ResourceNotFoundError
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient


def _download_report(pr_number: str) -> str | None:
    blob_name = f"ci/state/pr-impact/pr-{pr_number}/report.md"
    account_url = os.environ.get(
        "ADLS_ACCOUNT_URL", "https://stvtdpprd.blob.core.windows.net"
    )
    container = os.environ.get("ADLS_CONTAINER", "dbt-artifacts")
    client = BlobServiceClient(account_url, credential=DefaultAzureCredential())
    blob = client.get_blob_client(container=container, blob=blob_name)
    try:
        return blob.download_blob().readall().decode("utf-8")
    except ResourceNotFoundError:
        return None


def _post_comment(pr_number: str, body: str, marker: str) -> None:
    import urllib.error

    from .gh_comment import upsert_issue_comment

    token = os.environ["GITHUB_TOKEN"]
    repo = os.environ["GITHUB_REPOSITORY"]
    try:
        upsert_issue_comment(
            repo,
            pr_number,
            body,
            token,
            marker,
            user_agent="vt-dbt-ci-impact-comment",
        )
    except urllib.error.HTTPError as exc:
        print(exc.read().decode(), file=sys.stderr)
        raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr", required=True)
    parser.add_argument(
        "--report-file",
        type=Path,
        help="Local report markdown (preferred — use download_pr_impact_report.sh on GH)",
    )
    parser.add_argument(
        "--marker",
        default="### 📊 dbt slim-CI impact",
        help="Comment marker for upsert",
    )
    args = parser.parse_args()

    if args.report_file:
        if not args.report_file.exists():
            print(f"Report file missing: {args.report_file}", file=sys.stderr)
            return 0
        body = args.report_file.read_text()
    else:
        try:
            body = _download_report(args.pr)
        except Exception as exc:  # noqa: BLE001
            print(f"ADLS download failed: {exc}", file=sys.stderr)
            return 0
    if not body:
        print(f"No impact report in ADLS for PR {args.pr} — skipping comment.")
        return 0

    if not os.environ.get("GITHUB_TOKEN"):
        print(body)
        print("\n(GITHUB_TOKEN unset — printed report only.)", file=sys.stderr)
        return 0

    _post_comment(args.pr, body, args.marker)
    print(f"Posted PR impact comment on #{args.pr}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
