"""Thin async client over the local GitHub MCP server (stdio).

Read and write capabilities are separated twice:
  * our own allowlists (a read client cannot call a write tool, whatever the caller asks), and
  * the server's own read-only mode for read clients.
Deterministic stages use this directly instead of letting an LLM pick tools: fetching is not a
reasoning task and doing it in code is cheaper and fully reproducible.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
from contextlib import AsyncExitStack
from typing import Any, Protocol

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from ..config import MCP_IMAGE

READ_TOOLS = frozenset({
    "pull_request_read", "get_file_contents", "list_commits", "get_commit",
    "actions_list", "actions_get", "get_job_logs", "issue_read",
})
WRITE_TOOLS = frozenset({
    "pull_request_review_write", "add_comment_to_pending_review",
    "add_issue_comment", "update_issue_comment",
})
TOOLSETS = "pull_requests,repos,actions,issues"


class GitHubError(RuntimeError):
    pass


class GitHubClient(Protocol):
    async def call(self, tool: str, **args: Any) -> Any: ...


def parse_result(result: Any) -> Any:
    """MCP results are content items; GitHub MCP returns JSON text or embedded resources."""
    if getattr(result, "is_error", False) or getattr(result, "isError", False):
        msg = " ".join(getattr(c, "text", "") or "" for c in result.content)
        raise GitHubError(msg or "GitHub MCP tool error")
    texts: list[str] = []
    resources: list[str] = []
    for item in result.content:
        if getattr(item, "text", None) is not None:
            texts.append(item.text)
        elif (res := getattr(item, "resource", None)) is not None:
            if getattr(res, "text", None) is not None:
                resources.append(res.text)
            elif getattr(res, "blob", None) is not None:
                resources.append(base64.b64decode(res.blob).decode("utf-8", errors="replace"))
    # get_file_contents returns a status text item plus an embedded resource: the resource is
    # the payload. Otherwise prefer the last text item that parses as JSON.
    if resources:
        return resources[-1]
    for t in reversed(texts):
        try:
            return json.loads(t)
        except (json.JSONDecodeError, TypeError):
            continue
    return texts[-1] if texts else None


class McpGitHub:
    """Async context manager owning one MCP server process for a pipeline stage."""

    def __init__(self, token: str | None = None, *, write: bool = False):
        found = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        if not found:
            raise GitHubError("GITHUB_TOKEN is not set")
        self._token: str = found
        self._write = write
        self._allowed = READ_TOOLS | (WRITE_TOOLS if write else frozenset())
        self._stack: AsyncExitStack | None = None
        self._session: ClientSession | None = None

    def _server_params(self) -> StdioServerParameters:
        env = {
            **os.environ,
            "GITHUB_PERSONAL_ACCESS_TOKEN": self._token,
            "GITHUB_TOOLSETS": TOOLSETS,
            "GITHUB_READ_ONLY": "0" if self._write else "1",
        }
        # GITHUB_MCP_COMMAND lets CI/dev use a downloaded binary instead of docker.
        if cmd := os.environ.get("GITHUB_MCP_COMMAND"):
            return StdioServerParameters(command=cmd, args=["stdio"], env=env)
        return StdioServerParameters(
            command="docker",
            args=["run", "-i", "--rm", "-e", "GITHUB_PERSONAL_ACCESS_TOKEN",
                  "-e", "GITHUB_TOOLSETS", "-e", "GITHUB_READ_ONLY", MCP_IMAGE],
            env=env,
        )

    async def __aenter__(self) -> McpGitHub:
        self._stack = AsyncExitStack()
        try:
            read, write = await self._stack.enter_async_context(stdio_client(self._server_params()))
            self._session = await self._stack.enter_async_context(ClientSession(read, write))
            await self._session.initialize()
        except BaseException:
            await self._stack.aclose()
            raise
        return self

    async def __aexit__(self, *exc: Any) -> None:
        if self._stack:
            await self._stack.aclose()
        self._stack = self._session = None

    async def call(self, tool: str, **args: Any) -> Any:
        if tool not in self._allowed:
            raise GitHubError(f"tool {tool!r} not permitted for this client (write={self._write})")
        if self._session is None:
            raise GitHubError("client not started; use 'async with'")
        args = {k: v for k, v in args.items() if v is not None}
        # GitHub returns transient 5xx / secondary rate limits (seen live: 503 on issue comments).
        # Only reads are retried: a write that failed with 5xx may still have been applied, and
        # retrying it could post a duplicate comment.
        retries = RETRY_DELAYS if tool in READ_TOOLS else ()
        for delay in (*retries, None):
            try:
                return parse_result(await self._session.call_tool(tool, args))
            except GitHubError as exc:
                if delay is None or not is_transient(str(exc)):
                    raise
                await asyncio.sleep(0 if os.environ.get("AI_REVIEW_NO_BACKOFF") else delay)
        raise AssertionError("unreachable")


RETRY_DELAYS = (2.0, 5.0)
_TRANSIENT = re.compile(r"\b(500|502|503|504)\b|secondary rate limit|rate limit exceeded|timed? ?out|"
                        r"No server is currently available", re.I)


def is_transient(msg: str) -> bool:
    return bool(_TRANSIENT.search(msg))
