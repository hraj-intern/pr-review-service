"""Scripted ADK model for tests: picks a reply by the role's system prompt, records requests."""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Callable

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import PrivateAttr

ROLE_MARKERS = [("You triage", "triage"), ("CORRECTNESS only", "correctness"),
                ("application security reviewer", "security"), ("MAINTAINABILITY", "maintainability"),
                ("TESTS and CI", "test_gap"), ("verifying review findings", "verify")]


def system_text(req: LlmRequest) -> str:
    si = req.config.system_instruction if req.config else None
    if si is None:
        return ""
    if isinstance(si, str):
        return si
    return "".join(p.text or "" for p in getattr(si, "parts", []) or [])


def role_of(req: LlmRequest) -> str:
    text = system_text(req)
    return next((r for marker, r in ROLE_MARKERS if marker in text), "unknown")


class ScriptedLlm(BaseLlm):
    """`script(role, request) -> str | Exception`."""

    _script: Callable = PrivateAttr()
    _log: list = PrivateAttr()

    def __init__(self, model: str, script: Callable, log: list):
        super().__init__(model=model)
        self._script, self._log = script, log

    async def generate_content_async(self, llm_request: LlmRequest,
                                     stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        role = role_of(llm_request)
        # mirror LiteLlm: it uses llm_request.model when set, so a wrong value there is a real bug
        if llm_request.model and llm_request.model != self.model.split("|")[0]:
            raise type("BadRequestError", (Exception,), {})(f"LLM Provider NOT provided: {llm_request.model}")
        self._log.append({"model": self.model, "role": role, "system": system_text(llm_request)})
        out = self._script(role, llm_request, self.model)
        if isinstance(out, BaseException):
            raise out
        text = out if isinstance(out, str) else json.dumps(out)
        yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]),
                          usage_metadata=types.GenerateContentResponseUsageMetadata(
                              prompt_token_count=len(system_text(llm_request)) // 4,
                              candidates_token_count=len(text) // 4))


def factory(script: Callable, log: list):
    def make(model, key, timeout, max_tokens, extra):
        return ScriptedLlm(f"{model}|{key}", script, log)
    return make


class RateLimitError(Exception):
    status_code = 429
    retry_after = 30


class AuthenticationError(Exception):
    status_code = 401
