"""Subcommand dispatcher: ``python -m ci_impact <subcommand> [args...]``.

Each subcommand maps to a function of a CLI module. The subcommand token is
stripped from ``sys.argv`` so each module's argparse sees only its own args.
"""
from __future__ import annotations

import sys

from . import (
    api_consumer_gate,
    dag_log,
    datadiff_comment,
    enrich_ai,
    enrich_datadiff,
    enrich_rowstats,
    post_comment,
    pr_comment,
    publish,
    render,
    report,
    verify,
)

_CMDS = {
    "report": report.main,
    "dag-log": dag_log.main,
    "enrich-datadiff": enrich_datadiff.main,
    "enrich-ai": enrich_ai.main,
    "enrich-rowstats": enrich_rowstats.main,
    "datadiff-comment": datadiff_comment.main,
    "post-comment": post_comment.main,
    "pr-comment": pr_comment.main,
    "check-report": pr_comment.check_main,
    "verify": verify.main,
    "render": render.main,
    "publish": publish.main,
    "api-consumer-gate": api_consumer_gate.main,
}


def _main() -> int:
    if len(sys.argv) < 2 or sys.argv[1] not in _CMDS:
        sys.stderr.write("usage: python -m ci_impact {%s} ...\n" % "|".join(_CMDS))
        return 2
    cmd = sys.argv[1]
    sys.argv = [f"ci_impact {cmd}", *sys.argv[2:]]
    return _CMDS[cmd]()


if __name__ == "__main__":
    raise SystemExit(_main())
