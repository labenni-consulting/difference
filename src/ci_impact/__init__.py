"""CI-impact tooling package.

Public API mirrors the names the old loose ``ci_impact_lib`` / ``ci_parity_lib``
modules exposed at top level, so external consumers can do
``from ci_impact import build_impact_payload``.
"""
from __future__ import annotations

from .payload import (
    build_impact_payload,
    load_config,
    load_manifest,
    risk_verdict,
)

__all__ = [
    "build_impact_payload",
    "load_config",
    "load_manifest",
    "risk_verdict",
]
