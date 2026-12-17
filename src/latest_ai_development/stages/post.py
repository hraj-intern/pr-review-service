"""Stage: post/update the proposal comment and set the merge gate (opt-in: request.post).

In `propose` mode (default) nothing is published inline; humans decide via /ai-review commands.
In `auto` mode High/Critical findings are published immediately (still never an APPROVE).
"""

from __future__ import annotations

from google.adk.agents.invocation_context import InvocationContext

from ..config import ReviewConfig
from ..hitl import commands as C
from ..hitl.handler import gate_from_state, inline_body
from ..hitl.state import decode
from ..hitl.writer import GitHubWriter
from .base import Stage, deps


def gate_for_run(st: dict) -> tuple[str, str]:
    if st.get("error"):
        return "success", "AI review incomplete (service error) — not blocking"
    if st.get("skip"):
        return "success", f"AI review skipped: {st['skip']}"[:140]
    hidden_st = decode(st.get("proposal_md", "")) or {}
    return gate_from_state(hidden_st)


class PostStage(Stage):
    skippable: bool = False

    async def process(self, ctx: InvocationContext):
        st = ctx.session.state
        req = st.get("request") or {}
        if not req.get("post") or not st.get("pr") or not st.get("proposal_md"):
            return {}, None
        if "already reviewed" in str(st.get("skip") or ""):
            return {}, None      # nothing changed since the last posted review
        pr = st["pr"]
        cfg = ReviewConfig.model_validate(st.get("config") or {})
        comment_id = (st.get("prior") or {}).get("comment_id")
        body = st["proposal_md"]
        rest = deps.rest_factory()
        try:
            async with deps.github_factory(write=True) as gh:
                w = GitHubWriter(gh, rest, req["owner"], req["repo"])
                published = 0
                if cfg.mode == "auto" and not st.get("skip") and (hidden_st := decode(body)):
                    body, published = await self._auto_publish(w, req["number"], pr["head_sha"], body, hidden_st)
                comment_id = await w.upsert_comment(req["number"], body, comment_id)
                state, desc = gate_for_run(st)
                await w.set_gate(pr["head_sha"], state, desc)
        finally:
            await rest.aclose()
        msg = f"Posted proposal (comment {comment_id}); gate {state}"
        return {"posted": {"comment_id": comment_id, "gate": state, "published": published}}, \
            msg + (f"; auto-published {published}" if published else "")

    @staticmethod
    async def _auto_publish(w: GitHubWriter, number: int, sha: str, body: str, hst: dict) -> tuple[str, int]:
        done = hst.setdefault("published", {})
        chosen = [f for f in hst.get("findings", []) if f["sev"] in ("Critical", "High")
                  and f["fp"] not in done and f["fp"] not in hst.get("dismissed", {}) and f.get("path")]
        if not chosen:
            return body, 0
        comments = [{"id": f["id"], "path": f["path"], "line": f.get("line"), "body": inline_body(f)}
                    for f in chosen]
        res = await w.publish_review(number, sha, comments,
                                     f"AI review (auto mode): {len(chosen)} high-severity finding(s).",
                                     "REQUEST_CHANGES")
        failed = {x["id"] for x in res["failed"]}
        for f in chosen:
            if f["id"] not in failed:
                done[f["fp"]] = {"by": "auto"}
                body = C.mark(body, f["id"], "✅ posted")
        return C.with_state(body, hst), res["posted"]
