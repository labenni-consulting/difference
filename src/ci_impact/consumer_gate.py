"""Plumbing shared by the consumer-removal gates (``vt_api``, ``powerbi``).

Both gates answer the same question for a different consumer — "does this PR
remove a model something downstream still reads?" — and differ only in where
they get the removed set:

  * ``api_consumer_gate``    — manifest diff, inside slim-CI, which already has
    parsed baseline and current manifests to hand.
  * ``powerbi_removal_gate`` — the PR's file list, in a standalone workflow, so
    it can report a conclusion on every PR and be eligible as a required check
    (slim-CI carries a ``paths:`` filter and cannot).

Everything downstream of that difference is identical, and is here: reading an
exposure's refs out of committed YAML, the escape-label lookup, and the sticky
PR comment. Kept import-light on purpose — a gate that runs on every PR should
not need the azure SDK, so nothing here imports outside the standard library.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

from .gh_comment import delete_issue_comment_by_marker, upsert_issue_comment

REF_RE = re.compile(r"ref\(\s*['\"]([^'\"]+)['\"]\s*\)")


def depends_on_from_exposure_yaml(path: Path, name: str) -> set[str]:
    """Parse ``ref('model')`` entries under the named exposure in a YAML file.

    Scoped to one exposure by name rather than every exposure in the file: the
    file may hold others (``models/marts/_exposures.yml`` already holds two),
    and a gate for one consumer must not fail on another consumer's block.

    Read as text rather than parsed as YAML because the manifest is the richer
    source when a gate has one — this covers the window where the committed
    YAML is ahead of the manifest, and needs no yaml dependency.
    """
    if not path.is_file() or path.stat().st_size == 0:
        return set()
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return set()

    # Narrow to the named exposure block (next top-level "- name:" or EOF).
    name_match = re.search(rf"(?m)^\s*-\s*name:\s*{re.escape(name)}\s*$", text)
    if not name_match:
        return set()
    rest = text[name_match.end() :]
    next_exp = re.search(r"(?m)^\s*-\s*name:\s*\S+", rest)
    block = rest[: next_exp.start()] if next_exp else rest

    deps_match = re.search(r"(?m)^\s*depends_on:\s*$", block)
    if not deps_match:
        return set()
    deps_block = block[deps_match.end() :]
    out: set[str] = set()
    for line in deps_block.splitlines():
        if re.match(r"^\s*-\s*name:\s*", line):
            break
        if re.match(r"^\S", line) and not line.strip().startswith("#"):
            break
        match = REF_RE.search(line)
        if match:
            out.add(match.group(1))
    return out


def pr_has_label(repo: str, pr: str, label: str, token: str, *, user_agent: str) -> bool:
    """Is the escape label on the PR *right now*?

    Asked live rather than read from ``github.event.pull_request.labels``: that
    payload is a snapshot of the event that started the run, so on a re-run it
    still shows the labels as they were, and an escape hatch you apply after a
    red run would never take effect.

    Fail-closed — an API error means "not escaped", never "escaped".
    """
    url = f"https://api.github.com/repos/{repo}/issues/{pr}/labels"
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": user_agent,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            labels = json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        sys.stderr.write(
            f"warning: could not list PR labels ({exc.code}) — fail-closed (not escaped)\n"
        )
        return False
    except OSError as exc:
        sys.stderr.write(
            f"warning: could not list PR labels ({exc}) — fail-closed (not escaped)\n"
        )
        return False
    return any(item.get("name") == label for item in labels)


def append_summary(path: Path | None, body: str) -> None:
    if not path:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(body + "\n")


def format_ok_step_summary(*, gate_title: str, note: str) -> str:
    """Markdown block for a passing gate on ``GITHUB_STEP_SUMMARY``.

    Written even on pass — an empty summary on a required check looks like it did
    not run (same rationale as ``powerbi_exposure_removal_gate``).
    """
    return f"### {gate_title}\n\n{note}\n"


def try_upsert(
    repo: str, pr: str, body: str, token: str, marker: str, *, user_agent: str
) -> None:
    """Post or update the gate's one sticky comment. Never fatal on its own."""
    try:
        upsert_issue_comment(repo, pr, body, token, marker, user_agent=user_agent)
    except (urllib.error.HTTPError, OSError, RuntimeError) as exc:
        print(f"warning: could not upsert PR comment: {exc}", file=sys.stderr)


def try_clear_sticky(
    repo: str, pr: str, token: str, marker: str, *, user_agent: str, gate: str
) -> None:
    """Remove a prior sticky once the gate is clean.

    Without this a PR that fixed the problem keeps a comment saying it did not,
    which is the state a reviewer reads at merge time.
    """
    try:
        if delete_issue_comment_by_marker(repo, pr, token, marker, user_agent=user_agent):
            print(f"{gate}: cleared sticky PR comment")
    except (urllib.error.HTTPError, OSError, RuntimeError) as exc:
        print(f"warning: could not clear PR comment: {exc}", file=sys.stderr)
