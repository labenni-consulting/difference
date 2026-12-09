"""ci_page_url: the link the PR comment uses for the CI impact page."""
from __future__ import annotations

from ci_impact.urls import ci_page_url

BASE = "https://docs.example.net"


def test_template_points_at_standalone_page():
    cfg = {"ci_page_url_template": "https://site-impact{pr}.example.net/ci/overview?pr={pr}"}
    assert ci_page_url(cfg, "1544", BASE) == (
        "https://site-impact1544.example.net/ci/overview?pr=1544"
    )


def test_without_template_page_lives_under_base():
    assert ci_page_url({}, "1544", BASE) == f"{BASE}/ci/overview?pr=1544"
