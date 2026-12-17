"""HTTP service (company template contract): GET /health, GET /ready, POST /ask, POST /resume.

    POST /ask     {"pr": "<PR URL | owner/repo#12 | 12>", "mode": "draft" | "auto", "post": false}
      draft: report only (nothing written to GitHub unless "post": true — then the proposal
             comment + merge gate are posted, findings stay unpublished for a human).
      auto:  posts the proposal and publishes High/Critical findings as inline review comments.
    POST /resume  {"thread_id": "owner/repo#12", "value": "/ai-review publish F1", "context": {"user": "..."}}
      Human-in-the-loop decision on an existing proposal (same commands as PR comments).
      Disabled unless AI_REVIEW_API_COMMANDS=true: the API can't prove who the caller is, so it
      must sit behind platform auth before it may act for a named user.

Start: `python -m latest_ai_development.main` (Dockerfile CMD; reads PORT / API_HOST / API_ROOT_PATH).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import sys
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from .settings import bootstrap

settings = bootstrap()
logging.basicConfig(level=str(settings.log_level).upper(),
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)

API_ROOT_PATH = settings.normalized_api_root_path
COMMANDS_ENABLED = os.environ.get("AI_REVIEW_API_COMMANDS", "").lower() == "true"
# free-tier keys are paced per process; concurrent reviews would just queue on the same keys
_REVIEWS = asyncio.Semaphore(max(1, int(os.environ.get("AI_REVIEW_MAX_CONCURRENT", "1") or 1)))


class AskRequest(BaseModel):
    pr: str = Field(min_length=1, description="PR URL, owner/repo#number, or a number (uses AI_REVIEW_DEFAULT_REPO)")
    mode: Literal["draft", "auto"] = "draft"
    post: bool | None = Field(None, description="draft only: also post the proposal comment + gate")
    force: bool = Field(False, description="review again even if this commit was already reviewed")
    thread_id: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)


class AskResponse(BaseModel):
    thread_id: str
    status: Literal["completed", "skipped", "error"]
    flow_run_id: str
    pr: str | None = None
    mode: str
    posted: bool = False
    score: int | None = None
    verdict: str | None = None
    gate: str | None = None
    blocking: list[str] = Field(default_factory=list)
    findings: list[dict[str, Any]] = Field(default_factory=list)
    report_md: str | None = None
    usage: dict[str, Any] | None = None
    skip_reason: str | None = None


class ResumeRequest(BaseModel):
    thread_id: str = Field(min_length=1, description="PR reference the proposal belongs to")
    value: str = Field(min_length=1, description="an /ai-review command")
    context: dict[str, Any] = Field(default_factory=dict)


FINDING_FIELDS = ("id", "sev", "cat", "title", "path", "line", "src", "verified", "rule")


def _readiness() -> dict[str, Any]:
    from .models.pool import ModelPool, gateway_mode
    mcp_cmd = os.environ.get("GITHUB_MCP_COMMAND")
    mcp_ok = bool(shutil.which(mcp_cmd) or os.path.exists(mcp_cmd)) if mcp_cmd else bool(shutil.which("docker"))
    slots = len(ModelPool.from_env().slots)
    return {"github_token": bool(os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")),
            "mcp_server": mcp_ok, "llm_provider": "litellm-gateway" if gateway_mode() else "key-pool",
            "llm_slots": slots}


def _response(state: dict, *, flow_run_id: str, thread_id: str, mode: str) -> dict[str, Any]:
    from .hitl import state as hidden
    result = state.get("result") or {}
    report = state.get("proposal_md")
    skip = state.get("skip")
    status = "error" if state.get("error") else ("skipped" if skip and not result else "completed")
    pr = state.get("pr") or {}
    req = state.get("request") or {}
    return {
        "thread_id": thread_id, "status": status, "flow_run_id": flow_run_id, "mode": mode,
        "pr": pr.get("html_url") or (f"{req['owner']}/{req['repo']}#{req['number']}" if req.get("owner") else None),
        "posted": bool(state.get("posted")),
        "score": result.get("score"), "verdict": result.get("verdict"), "gate": result.get("gate"),
        "blocking": result.get("blocking") or [],
        "findings": [{k: f.get(k) for k in FINDING_FIELDS} for f in state.get("findings") or []],
        "report_md": hidden._RX.sub("", report).lstrip() if report else None,   # state blob is for the bot
        "usage": state.get("llm_usage"),
        "skip_reason": skip,
    }


@asynccontextmanager
async def lifespan(application: FastAPI):
    application.state.started = datetime.now().isoformat()
    logger.info("service ready | root_path=%r | %s", API_ROOT_PATH, _readiness())
    yield


app = FastAPI(title=settings.app_name, version="0.2.0", root_path=API_ROOT_PATH, lifespan=lifespan,
              description="Multi-agent PR review (Google ADK + GitHub MCP)")


@app.get("/health")
async def health() -> dict[str, Any]:
    """Liveness only: the process is up."""
    return {"status": "ok", "timestamp": datetime.now().isoformat()}


@app.get("/ready")
async def ready() -> dict[str, Any]:
    """Readiness: a GitHub token and an MCP server are available. LLM keys are optional (without
    them the review runs code analysis only), so they are reported, not required."""
    checks = _readiness()
    if not (checks["github_token"] and checks["mcp_server"]):
        raise HTTPException(status_code=503, detail={"status": "not_ready", **checks})
    return {"status": "ready", **checks}


async def ask(payload: AskRequest, http_request: Request) -> Any:
    from .__main__ import run_review
    from .github.pr_ref import PRRefError

    flow_run_id = uuid4().hex[:12]
    post = payload.mode == "auto" or bool(payload.post)
    logger.info("Request started | flow_run_id=%s | pr=%s | mode=%s | post=%s",
                flow_run_id, payload.pr, payload.mode, post)
    try:
        async with _REVIEWS:
            state = await run_review(payload.pr, "auto" if payload.mode == "auto" else "propose",
                                     payload.force, post=post)
    except PRRefError as exc:
        raise HTTPException(status_code=422, detail={"message": str(exc)}) from exc
    except Exception:
        logger.exception("Request failed | flow_run_id=%s", flow_run_id)
        return JSONResponse(status_code=500, content={
            "status": "error", "flow_run_id": flow_run_id,
            "response": "Something went wrong. Please contact your administrator."})
    req = state.get("request") or {}
    thread_id = payload.thread_id or (f"{req['owner']}/{req['repo']}#{req['number']}" if req else flow_run_id)
    logger.info("Request completed | flow_run_id=%s | thread_id=%s", flow_run_id, thread_id)
    return _response(state, flow_run_id=flow_run_id, thread_id=thread_id, mode=payload.mode)


async def resume(request: ResumeRequest, http_request: Request) -> dict[str, Any]:
    from .__main__ import run_command
    from .github.pr_ref import PRRefError, parse_pr_ref

    user = str(request.context.get("user") or "").strip()
    if not user:
        raise HTTPException(status_code=422, detail="context.user is required (permissions are checked for it)")
    try:
        ref = parse_pr_ref(request.thread_id, os.environ.get("AI_REVIEW_DEFAULT_REPO"))
    except PRRefError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    ev = {"owner": ref.owner, "repo": ref.repo, "number": ref.number, "user": user, "body": request.value}
    try:
        result = await run_command(ev)
    except Exception as exc:
        logger.exception("Command failed | thread_id=%s", request.thread_id)
        raise HTTPException(status_code=500, detail="Command failed") from exc
    return {"thread_id": request.thread_id, "status": "completed", "result": result}


app.post("/ask", response_model=AskResponse)(ask)
if COMMANDS_ENABLED:
    app.post("/resume")(resume)

if API_ROOT_PATH:   # also serve under the root path when the ingress doesn't strip it (template pattern)
    app.add_api_route(f"{API_ROOT_PATH}/health", health, methods=["GET"], include_in_schema=False)
    app.add_api_route(f"{API_ROOT_PATH}/ready", ready, methods=["GET"], include_in_schema=False)
    app.add_api_route(f"{API_ROOT_PATH}/ask", ask, methods=["POST"], include_in_schema=False)
    if COMMANDS_ENABLED:
        app.add_api_route(f"{API_ROOT_PATH}/resume", resume, methods=["POST"], include_in_schema=False)


def test() -> None:
    """`uv run test [PR]`: one draft review from the command line."""
    from .__main__ import run_review
    pr = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("AI_REVIEW_TEST_PR", "")
    if not pr:
        raise SystemExit("usage: test <PR URL | owner/repo#n>")
    state = asyncio.run(run_review(pr, "propose"))
    print(json.dumps(_response(state, flow_run_id="cli", thread_id=pr, mode="draft"), default=str, indent=2))


def run_with_trigger() -> None:
    """`uv run run_with_trigger '{"pr": "...", "mode": "draft"}'`."""
    from .__main__ import run_review
    if len(sys.argv) < 2:
        raise ValueError("Provide JSON payload")
    p = AskRequest.model_validate(json.loads(sys.argv[1]))
    post = p.mode == "auto" or bool(p.post)
    state = asyncio.run(run_review(p.pr, "auto" if p.mode == "auto" else "propose", p.force, post=post))
    print(json.dumps(_response(state, flow_run_id="cli", thread_id=p.pr, mode=p.mode), default=str))


def run() -> None:
    import uvicorn
    uvicorn.run("latest_ai_development.main:app", host=settings.api_host, port=settings.port,
                reload=settings.debug, log_level=str(settings.log_level).lower())


if __name__ == "__main__":
    run()
