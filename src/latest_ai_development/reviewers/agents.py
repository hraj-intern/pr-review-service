"""ADK LlmAgent factories for each review role + role-assignment fallback."""

from __future__ import annotations

import time

from google.adk.agents import LlmAgent, ParallelAgent
from google.adk.agents.readonly_context import ReadonlyContext
from google.genai import types

from ..analyzers.filters import is_test_file
from ..analyzers.risk import SECURITY_TAGS
from ..models.pool import ModelPool, PooledLlm
from . import context as C
from . import prompts as P

SOURCE_LANGS = {"python", "javascript", "typescript", "java", "kotlin", "go", "ruby", "php", "csharp",
                "rust", "scala", "swift", "c", "cpp", "shell", "sql", "terraform", "docker", "yaml"}
MAX_FINDINGS = 8
REVIEW_ROLES = ("correctness", "security", "maintainability", "test_gap")
MIN_MAINTAINABILITY_ADDITIONS = 15


def fallback_assign(st: dict) -> dict[str, list[str]]:
    """Deterministic assignment used when triage is unavailable (and to sanity-fill triage)."""
    files = C.active_files(st)
    sec_signal = {f["path"] for f in (st.get("code_findings") or []) if f["cat"] == "security"}
    src = [f for f in files if f.language in SOURCE_LANGS and not is_test_file(f.path) and f.status != "removed"]
    return {
        "correctness": [f.path for f in src if f.additions >= 3],
        "security": [f.path for f in files if set(f.risk_tags) & SECURITY_TAGS or f.path in sec_signal],
        "maintainability": [f.path for f in src if f.additions >= 10],
    }


def assigned(st: dict, role: str) -> list[str]:
    tri = (st.get("triage") or {}).get("assign")
    fb = fallback_assign(st)[role]
    if not tri:
        return fb
    # triage may narrow the scope, but scanner security signals always reach the security reviewer
    paths = list(dict.fromkeys(tri.get(role, []) + ([p for p in fb if p in
                 {f["path"] for f in (st.get("code_findings") or []) if f["cat"] == "security"}]
                 if role == "security" else [])))
    return paths


def _state(ctx) -> dict:
    s = ctx.state
    return s.to_dict() if hasattr(s, "to_dict") else dict(s)


def _skip(reason: str) -> types.Content:
    return types.Content(role="model", parts=[types.Part(text=f'{{"skipped": "{reason}"}}')])


def _should_skip(st: dict, role: str) -> str | None:
    if st.get("skip"):
        return "pipeline skipped"
    if role == "triage":
        return None
    if role == "test_gap":
        cov, ci = st.get("coverage") or {}, st.get("ci") or {}
        return None if (cov.get("uncovered") or ci.get("failed_jobs")) else "no coverage gaps or CI failures"
    paths = assigned(st, role)
    if not paths:
        return "no files assigned"
    if role == "maintainability":
        adds = sum(f.additions for f in C.active_files(st) if f.path in set(paths))
        if adds < MIN_MAINTAINABILITY_ADDITIONS:
            return "change too small"
    return None


def _before(role: str, agent_name: str):
    async def cb(callback_context):
        st = _state(callback_context)
        now = round(time.time(), 3)
        if reason := _should_skip(st, role):
            callback_context.state[f"raw_{role}"] = f'{{"skipped": "{reason}"}}'
            callback_context.state[f"trace_{agent_name}"] = {"start": now, "end": now, "status": "skipped",
                                                             "note": reason}
            return _skip(reason)
        callback_context.state[f"trace_{agent_name}"] = {"start": now, "end": None, "status": "running"}
        return None
    return cb


def _after(agent_name: str):
    async def cb(callback_context):
        t = dict(callback_context.state.get(f"trace_{agent_name}") or {})
        if t.get("status") == "running":
            t.update(end=round(time.time(), 3), status="ok")
            callback_context.state[f"trace_{agent_name}"] = t
        return None
    return cb


def _instruction(role: str):
    def build(ctx: ReadonlyContext) -> str:
        st = _state(ctx)
        if role == "triage":
            return f"{P.TRIAGE}\n\n{C.triage_input(st)}"
        if role == "test_gap":
            return f"{P.reviewer_system(role, MAX_FINDINGS)}\n\n{C.test_gap_input(st)}"
        body, _ = C.reviewer_input(st, role, assigned(st, role))
        return f"{P.reviewer_system(role, MAX_FINDINGS)}\n\n{body}"
    return build


def agent_name(role: str) -> str:
    return {"triage": "triage", "verify": "verifier"}.get(role, f"{role}_reviewer")


def llm_agent(pool: ModelPool, role: str) -> LlmAgent:
    name = agent_name(role)
    return LlmAgent(
        name=name,
        description=f"{role} LLM role",
        model=PooledLlm(pool, role),
        instruction=_instruction(role),
        include_contents="none",
        before_agent_callback=_before(role, name),
        after_agent_callback=_after(name),
        output_key=f"raw_{role}",
    )


def verify_agent(pool: ModelPool) -> LlmAgent:
    def build(ctx: ReadonlyContext) -> str:
        st = _state(ctx)
        return f"{P.VERIFY}\n\n{C.verify_input(st, verify_candidates(st))}"

    async def before(callback_context):
        st = _state(callback_context)
        now = round(time.time(), 3)
        if st.get("skip") or not verify_candidates(st):
            callback_context.state["raw_verify"] = '{"skipped": "nothing to verify"}'
            callback_context.state["trace_verifier"] = {"start": now, "end": now, "status": "skipped",
                                                        "note": "nothing to verify"}
            return _skip("nothing to verify")
        callback_context.state["trace_verifier"] = {"start": now, "end": None, "status": "running"}
        return None

    return LlmAgent(name="verifier", description="verify high/critical LLM findings",
                    model=PooledLlm(pool, "verify"), instruction=build, include_contents="none",
                    before_agent_callback=before, after_agent_callback=_after("verifier"),
                    output_key="raw_verify")


def verify_candidates(st: dict) -> list[dict]:
    """Only Critical/High LLM findings are worth a verification call."""
    return [f for f in (st.get("llm_findings") or []) if f["sev"] in ("Critical", "High")][:10]


def review_fanout(pool: ModelPool) -> ParallelAgent:
    return ParallelAgent(name="review_fanout", description="specialist reviewers in parallel",
                         sub_agents=[llm_agent(pool, r) for r in REVIEW_ROLES])
