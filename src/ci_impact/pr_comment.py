"""The impact comment of a PR: the link to the impact page plus the data diff.

Three texts, so a CI job always has something true to post:

- the data diff (``datadiff_comment``), with the PR's own files read from the GitHub API;
- only the link, when that fails;
- a note that the latest push has no report. It replaces an older comment, but is no reason
  to post a new one: the step output ``only_update=true`` tells the workflow so.

``check-report`` is the guard in front of it: a stored report can be of an earlier push. It exits 0 for the
latest push and ``STALE`` for another commit; any other code is a failure.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
from pathlib import Path

from .datadiff_comment import build_comment
from .gh_comment import list_paginated

STALE = 3  # check-report: report of another commit; a crash exits 1, argparse 2
TITLE = "### 🔍 Impact op de data"
NO_REPORT = (f"{TITLE}\n\nVoor de laatste push is er geen impactrapport, dus ook geen datavergelijking. "
             "Zie het log van de CI-run.\n")


def changed_files(repo: str, pr: str, token: str) -> set[str]:
    """The files of the PR itself, not of the manifest diff: that baseline can lag behind main, and then
    models of an already merged PR would count as this PR's. A renamed file is listed under both names:
    its old model was removed by this PR."""
    files = list_paginated(f"https://api.github.com/repos/{repo}/pulls/{pr}/files?per_page=100", token)
    return {f[key] for f in files for key in ("filename", "previous_filename") if f.get(key)}


def _link_only(page_url: str | None) -> str:
    page = f"**[Open de impactpagina]({page_url})** (Microsoft-login)" if page_url else \
        "De impactpagina is in deze run niet uitgerold."
    return f"{TITLE}\n\n{page}\n\nDe datavergelijking kon niet in dit comment worden gezet; zie het log van de CI-run.\n"


def comment_text(report: Path, *, repo: str, pr: str, token: str, page_url: str | None = None) -> tuple[str, bool]:
    """The comment and whether it may only replace an existing one."""
    if not report.is_file() or not report.stat().st_size:
        return NO_REPORT, True
    try:
        files = changed_files(repo, pr, token)
        if not files:
            raise ValueError(f"GitHub lists no files for PR {pr}")
        return build_comment(json.loads(report.read_text()), changed_files=files, page_url=page_url), False
    except Exception as exc:  # noqa: BLE001 - whatever breaks here, the PR keeps its link
        traceback.print_exc()
        print(f"::warning::Data diff for the PR comment could not be written ({type(exc).__name__}: {exc}); "
              "the comment has only the link.")
        return _link_only(page_url), False


def is_of_commit(report: Path, head_sha: str) -> bool:
    """Whether the report was built from ``head_sha``; it holds the first characters of its commit."""
    commit = json.loads(report.read_text()).get("commit_sha") or ""
    if commit and head_sha.startswith(commit):
        return True
    print(f"::warning::The impact report is of commit {commit or 'unknown'}, not of {head_sha[:9]}; it is not used.")
    return False


def check_main() -> int:
    """0: the report may be used; ``STALE``: it is of another commit. An unreadable report raises."""
    parser = argparse.ArgumentParser(description=f"Exit {STALE} when ci_impact.json is of another commit; "
                                                 "any other non-zero code is a failure")
    parser.add_argument("--input", type=Path, required=True, help="ci_impact.json")
    parser.add_argument("--head-sha", required=True, help="Full SHA of the PR head; empty (run by hand) accepts any report")
    args = parser.parse_args()
    return 0 if not args.head_sha or is_of_commit(args.input, args.head_sha) else STALE


def main() -> int:
    parser = argparse.ArgumentParser(description="Write the impact comment of a PR (link + data diff)")
    parser.add_argument("--pr", required=True)
    parser.add_argument("--input", type=Path, required=True, help="ci_impact.json; may be missing")
    parser.add_argument("--page-url", default=None, help="Impact page of this run; empty when it was not deployed")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", ""), help="owner/name")
    args = parser.parse_args()
    text, only_update = comment_text(args.input, repo=args.repo, pr=args.pr, page_url=args.page_url or None,
                                     token=os.environ.get("GITHUB_TOKEN", ""))
    args.output.write_text(text)
    if step_output := os.environ.get("GITHUB_OUTPUT"):
        with open(step_output, "a") as fh:
            fh.write(f"only_update={str(only_update).lower()}\n")
    print(f"Wrote {args.output} ({len(text)} characters)", file=sys.stderr)
    return 0
