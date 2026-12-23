"""Unit tests for ci_impact.gh_comment Link pagination."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

from ci_impact.gh_comment import list_issue_comments


def test_list_issue_comments_follows_link_next():
    page1 = [{"id": 1, "body": "a"}]
    page2 = [{"id": 2, "body": "b <!-- marker -->"}]

    def fake_urlopen(req, timeout=30):  # noqa: ARG001
        url = req.full_url if hasattr(req, "full_url") else req.get_full_url()
        resp = MagicMock()
        if "page=2" in url or url.endswith("page=2"):
            resp.read.return_value = json.dumps(page2).encode()
            resp.headers = {}
        else:
            resp.read.return_value = json.dumps(page1).encode()
            resp.headers = {
                "Link": '<https://api.github.com/repos/o/r/issues/1/comments?per_page=100&page=2>; rel="next"'
            }
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    with patch("ci_impact.gh_comment.urllib.request.urlopen", side_effect=fake_urlopen):
        comments = list_issue_comments("o/r", "1", "tok")
    assert [c["id"] for c in comments] == [1, 2]
