"""ci_page_url: the link the PR comment uses for the CI impact page."""
from __future__ import annotations

from ci_impact import urls as urls_mod
from ci_impact.urls import ci_check_urls, ci_page_url

BASE = "https://docs.example.net"


def test_template_points_at_standalone_page():
    cfg = {"ci_page_url_template": "https://site-impact{pr}.example.net/ci/overview?pr={pr}"}
    assert ci_page_url(cfg, "1544", BASE) == (
        "https://site-impact1544.example.net/ci/overview?pr=1544"
    )


def test_without_template_page_lives_under_base():
    assert ci_page_url({}, "1544", BASE) == f"{BASE}/ci/overview?pr=1544"


def test_template_result_is_stripped():
    cfg = {"ci_page_url_template": "https://x-impact{pr}.example/ci/overview?pr={pr}\n"}
    assert ci_page_url(cfg, "7", BASE) == "https://x-impact7.example/ci/overview?pr=7"


def test_empty_pr_number_falls_back_to_base():
    cfg = {"ci_page_url_template": "https://x-impact{pr}.example/ci/overview?pr={pr}"}
    assert ci_page_url(cfg, "", BASE) == f"{BASE}/ci/overview?pr="


TEMPLATE_CFG = {"ci_page_url_template": "https://x-impact{pr}.example/ci/overview?pr={pr}"}


def test_check_urls_follow_the_comment_link_host():
    base, overview = ci_check_urls(TEMPLATE_CFG, "9")
    assert overview == "https://x-impact9.example/ci/overview?pr=9"
    assert base == "https://x-impact9.example"


def test_check_urls_explicit_base_override_wins():
    base, overview = ci_check_urls(TEMPLATE_CFG, "9", "https://other.example/")
    assert base == "https://other.example"
    assert overview == "https://other.example/ci/overview?pr=9"


def test_check_urls_without_template_use_docglow_preview(monkeypatch):
    monkeypatch.setattr(urls_mod, "docglow_preview_url", lambda pr: f"https://pr{pr}.example")
    assert ci_check_urls({}, "9") == (
        "https://pr9.example",
        "https://pr9.example/ci/overview?pr=9",
    )
