"""Stage: consolidate code + LLM findings, score, merge readiness (no LLM)."""

from __future__ import annotations

from google.adk.agents.invocation_context import InvocationContext

from .. import scoring
from ..analyzers import diff as D
from ..analyzers import secrets
from ..schemas import FileChange, Finding
from .base import Stage

REDACT_FIELDS = ("title", "evidence", "impact", "fix", "example")


class ConsolidateStage(Stage):
    async def process(self, ctx: InvocationContext):
        st = ctx.session.state
        files = [FileChange.model_validate(f) for f in st["files"]]
        raw = [Finding.model_validate(x) for x in (st.get("code_findings") or []) + (st.get("llm_findings") or [])]
        # LLM reviewers quote code verbatim, including secrets: redact everything before it can be
        # rendered into a PR comment or the hidden state
        values = secrets.secret_values([ln for f in files if not f.ignored_reason for ln in D.added_text(f.hunks)])
        raw = [f.model_copy(update={k: secrets.redact(getattr(f, k), values) for k in REDACT_FIELDS})
               for f in raw]
        commentable = {f.path: D.commentable_lines(f.hunks) for f in files if not f.ignored_reason}
        prior = (st.get("prior") or {}).get("state") or {}
        dismissed = set(prior.get("dismissed", {}))

        kept, suppressed = scoring.consolidate(raw, commentable, dismissed)
        changed = sum(f.additions + f.deletions for f in files if not f.ignored_reason)
        quality = scoring.score(kept, changed)
        verdict, gate = scoring.readiness(kept, quality)
        blocking = [f.id for f in kept if scoring.blocks(f)]
        return {
            "findings": [f.model_dump() | {"fp": f.fp} for f in kept],
            "suppressed_count": len(suppressed),
            "result": {"score": quality, "verdict": verdict, "gate": gate, "blocking": blocking,
                       "changed_lines": changed},
        }, f"Consolidated {len(kept)} finding(s); score {quality}/100; gate {gate}."
