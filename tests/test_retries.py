"""Transient GitHub failures (seen live in a CI-like container: 503 'No server is currently available')."""

from types import SimpleNamespace

import httpx
import pytest

from latest_ai_development.github.mcp_client import GitHubError, McpGitHub, is_transient
from latest_ai_development.github.rest import GitHubRest


class Session:
    def __init__(self, failures):
        self.failures, self.calls = list(failures), 0

    async def call_tool(self, tool, args):
        self.calls += 1
        if self.failures:
            msg = self.failures.pop(0)
            return SimpleNamespace(is_error=True, content=[SimpleNamespace(text=msg)])
        return SimpleNamespace(is_error=False, content=[SimpleNamespace(text='{"ok": true}')])


def client(failures, write=False):
    c = McpGitHub(token="x", write=write)
    c._session = Session(failures)
    return c


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setenv("AI_REVIEW_NO_BACKOFF", "1")


async def test_read_retried_on_503_then_succeeds():
    c = client(["failed to get issue comments: 503 No server is currently available"])
    assert await c.call("issue_read", method="get_comments") == {"ok": True}
    assert c._session.calls == 2


async def test_read_gives_up_after_retries():
    c = client(["502 bad gateway"] * 5)
    with pytest.raises(GitHubError, match="502"):
        await c.call("pull_request_read", method="get")
    assert c._session.calls == 3


async def test_non_transient_error_not_retried():
    c = client(["404 Not Found"])
    with pytest.raises(GitHubError, match="404"):
        await c.call("pull_request_read", method="get")
    assert c._session.calls == 1


async def test_writes_never_retried_to_avoid_duplicate_comments():
    c = client(["503 service unavailable"], write=True)
    with pytest.raises(GitHubError):
        await c.call("add_issue_comment", body="x")
    assert c._session.calls == 1


@pytest.mark.parametrize("msg,ok", [("503 x", True), ("You have exceeded a secondary rate limit", True),
                                    ("401 Bad credentials", False), ("422 Unprocessable", False)])
def test_is_transient(msg, ok):
    assert is_transient(msg) is ok


async def test_rest_retries_5xx_for_idempotent_calls():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(503 if len(seen) == 1 else 201, json={})
    rest = GitHubRest(token="x", client=httpx.AsyncClient(base_url="https://api.github.com",
                                                         transport=httpx.MockTransport(handler)))
    await rest.set_status("o", "r", "sha", "success", "ok")
    assert len(seen) == 2
    await rest.aclose()
