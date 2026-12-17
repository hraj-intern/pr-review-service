"""Deterministic stages around the LLM agents: parse, validate, apply verdicts, record usage."""

from __future__ import annotations

from typing import Any

from google.adk.agents.invocation_context import InvocationContext

from ..models.pool import ModelPool
from ..reviewers import parse as R
from ..reviewers.agents import assigned, fallback_assign, verify_candidates
from ..reviewers.context import active_files
from ..schemas import Finding
from .base import Stage

DOWNGRADE = {"Critical": "High", "High": "Medium", "Medium": "Low", "Low": "Low"}
ROLES = ("correctness", "security", "maintainability", "test_gap")


def _status(raw: str | None) -> dict:
    data = R.extract_json(raw)
    if isinstance(data, dict) and "skipped" in data:
        return {"ok": True, "skipped": data["skipped"]}
    return {}


class TriageParseStage(Stage):
    async def process(self, ctx: InvocationContext):
        st = ctx.session.state
        raw = st.get("raw_triage")
        tri = R.parse_triage(raw, active_files(st))
        if tri is None:
            err = (R.extract_json(raw) or {}).get("error", "unparseable") if raw else "no output"
            return {"triage": {"summary": None, "assign": fallback_assign(st), "fallback": True},
                    "reviewers": {"triage": {"ok": False, "error": err}}}, \
                f"Triage unavailable ({err}); using deterministic assignment."
        return {"triage": tri, "summary": tri["summary"], "reviewers": {"triage": {"ok": True}}}, \
            "Triage: " + ", ".join(f"{r}={len(p)}" for r, p in tri["assign"].items())


class ReviewParseStage(Stage):
    async def process(self, ctx: InvocationContext):
        st = ctx.session.state
        files = active_files(st)
        reviewers: dict[str, Any] = dict(st.get("reviewers") or {})
        findings: list[Finding] = []
        for role in ROLES:
            raw = st.get(f"raw_{role}")
            if skipped := _status(raw):
                reviewers[role] = skipped
                continue
            allowed = {f.path for f in files} if role == "test_gap" else set(assigned(dict(st), role))
            got, status = R.parse_findings(role, raw, files, allowed)
            reviewers[role] = status
            findings += got
        for i, f in enumerate(findings, start=1):
            f.id = f"L{i}"   # temporary ids for verification; final ids are assigned at consolidation
        kept = sum(r.get("kept", 0) for r in reviewers.values())
        dropped = sum(r.get("dropped", 0) for r in reviewers.values())
        return {"llm_findings": [f.model_dump() for f in findings], "reviewers": reviewers}, \
            f"LLM review: {kept} finding(s) kept, {dropped} dropped by validation."


class VerifyApplyStage(Stage):
    async def process(self, ctx: InvocationContext):
        st = ctx.session.state
        reviewers = dict(st.get("reviewers") or {})
        cands = verify_candidates(dict(st))
        if not cands:
            return {}, None
        verdicts = R.parse_verdicts(st.get("raw_verify"), {c["id"] for c in cands})
        if verdicts is None:
            err = (R.extract_json(st.get("raw_verify")) or {}).get("error", "unparseable")
            reviewers["verify"] = {"ok": False, "error": err}
            # unverified LLM findings never block; nothing else to do (fail open)
            return {"reviewers": reviewers}, "Verification unavailable; LLM findings stay unverified."
        out, dropped = [], 0
        for f in (st.get("llm_findings") or []):
            v = verdicts.get(f["id"])
            if v is None:
                out.append(f)
            elif v["verdict"] == "false_positive":
                dropped += 1
            elif v["verdict"] == "downgrade":
                out.append({**f, "sev": DOWNGRADE[f["sev"]], "verified": True})
            else:
                out.append({**f, "verified": True})
        reviewers["verify"] = {"ok": True, "checked": len(cands), "false_positives": dropped}
        return {"llm_findings": out, "reviewers": reviewers}, \
            f"Verified {len(cands)} finding(s); {dropped} false positive(s) removed."


class UsageStage(Stage):
    """Snapshot pool usage into state for the report (pool lives outside session state)."""

    pool: Any = None
    skippable: bool = False

    async def process(self, ctx: InvocationContext):
        pool: ModelPool | None = self.pool
        if pool is None:
            return {}, None
        u = pool.usage.as_dict()
        return {"llm_usage": u}, (f"LLM usage: {u['calls']} call(s), {u['total_tokens']} tokens, "
                                   f"{u['cache_hits']} cache hit(s).")
