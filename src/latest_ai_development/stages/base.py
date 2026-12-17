"""Shared stage plumbing + dependency injection for GitHub clients.

Stages communicate only through session state (JSON-serialisable values). Tests swap
`deps.github_factory` / `deps.rest_factory` for offline fakes.
"""

from __future__ import annotations

import os
import time
from collections.abc import AsyncGenerator, Callable
from typing import Any

from google.adk.agents import BaseAgent
from google.adk.agents.invocation_context import InvocationContext
from google.adk.events import Event, EventActions
from google.genai import types


class Deps:
    def __init__(self) -> None:
        self.github_factory: Callable[..., Any] = self._default_github
        self.rest_factory: Callable[[], Any] = self._default_rest

    @staticmethod
    def _default_github(write: bool = False):
        from ..github.mcp_client import McpGitHub
        return McpGitHub(write=write)

    @staticmethod
    def _default_rest():
        from ..github.rest import GitHubRest
        return GitHubRest()


deps = Deps()

# Pipeline agents in execution order (the four reviewers run in parallel). Used for the trace.
TRACE_ORDER = ("ingest", "ci", "preanalysis", "triage", "triage_parse", "correctness_reviewer",
               "security_reviewer", "maintainability_reviewer", "test_gap_reviewer", "review_parse",
               "verifier", "verify_apply", "consolidate", "usage")
LLM_ROLE_OF = {"triage": "triage", "correctness_reviewer": "correctness", "security_reviewer": "security",
               "maintainability_reviewer": "maintainability", "test_gap_reviewer": "test_gap",
               "verifier": "verify"}


def in_ci() -> bool:
    return os.environ.get("GITHUB_ACTIONS") == "true"


class Stage(BaseAgent):
    """Base for code-only stages. Subclasses implement `process(ctx) -> (state_delta, message)`.

    Not `run`: ADK 2.x declares a final `BaseNode.run(*, ctx, node_input)` that Workflow calls."""

    skippable: bool = True

    async def process(self, ctx: InvocationContext) -> tuple[dict[str, Any], str | None]:
        raise NotImplementedError

    async def _run_async_impl(self, ctx: InvocationContext) -> AsyncGenerator[Event, None]:
        if self.skippable and ctx.session.state.get("skip"):
            return
        started = time.time()
        try:
            delta, message = await self.process(ctx)
            status = "ok"
        except Exception as exc:  # noqa: BLE001 — fail open: record and let later stages report it
            reason = f"{self.name} failed: {type(exc).__name__}: {exc}"
            delta, message = {"skip": reason, "error": True}, f"Review could not be completed — {reason[:400]}"
            status = "error"
        # one key per agent: parallel agents never overwrite each other's trace entry
        delta = {**delta, f"trace_{self.name}": {"start": round(started, 3), "end": round(time.time(), 3),
                                                 "status": status}}
        content = types.Content(role="model", parts=[types.Part(text=message)]) if message else None
        yield Event(invocation_id=ctx.invocation_id, author=self.name, branch=ctx.branch,
                    content=content, actions=EventActions(state_delta=delta))
