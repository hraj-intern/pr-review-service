"""Executes `/ai-review` commands from PR comments (GitHub `issue_comment` events).

Trust model:
  * commands are checked against the commenter's repository role (REST permission API);
  * hidden state is only read from the bot's own comment (forged state is ignored);
  * ticked checkboxes live in the bot's comment, which only users with write access can edit;
  * actions on a stale review (PR has new commits) are refused, except rerun/help/explain.
"""

from __future__ import annotations

import os
from typing import Any

from google.adk.models.llm_request import LlmRequest
from google.genai import types

from ..analyzers import secrets
from ..github.mcp_client import GitHubError
from ..github.reader import GitHubReader
from ..models.pool import AllModelsFailed, BudgetExceeded, ModelPool, response_text
from ..reviewers import prompts as P
from ..stages.base import deps
from ..stages.render import e_block, e_md
from . import commands as C
from . import state as hidden
from .writer import GitHubWriter

SEV_ICON = {"Critical": "🔴", "High": "🟠", "Medium": "🟡", "Low": "⚪"}
FP_MARK = "<!-- ai-review:fp {fp} -->"


def is_bot_user(user: str, user_type: str = "User") -> bool:
    return user_type == "Bot" or user.endswith("[bot]") or user == hidden.bot_login()


def inline_body(f: dict) -> str:
    parts = [f"{SEV_ICON.get(f['sev'], '')} **{f['sev']}** — {e_md(f['title'])}"]
    if f.get("impact"):
        parts.append(f"**Impact:** {e_md(f['impact'])}")
    parts.append(f"**Fix:** {e_md(f.get('fix') or '')}")
    if f.get("example"):
        parts.append("```\n" + e_block(f["example"]).replace("\n  ", "\n").strip() + "\n```")
    src = "AI reviewer, verified" if f.get("verified") else ("AI reviewer" if f.get("src") == "llm" else "static check")
    parts.append(f"<sub>{f['id']} · {src} · AI review</sub>")
    parts.append(FP_MARK.format(fp=f["fp"]))
    return "\n\n".join(parts)


def gate_from_state(st: dict) -> tuple[str, str]:
    """Merge gate after human decisions: dismissed blockers no longer block; override unblocks."""
    if st.get("override"):
        o = st["override"]
        return "success", f"Overridden by @{o['by']}: {o['reason']}"
    dismissed = set(st.get("dismissed", {}))
    by_id = {f["id"]: f for f in st.get("findings", [])}
    blocking = [i for i in st.get("blocking", []) if i in by_id and by_id[i]["fp"] not in dismissed]
    if blocking:
        return "failure", f"{len(blocking)} critical issue(s): {', '.join(blocking)}"
    return "success", "No blocking issues" + (" (critical dismissed by reviewer)" if st.get("blocking") else "")


class Handler:
    def __init__(self, owner: str, repo: str, number: int, pool: ModelPool | None = None,
                 allow_self: bool = False):
        self.owner, self.repo, self.number = owner, repo, number
        self.pool = pool
        # local testing with a personal token: the "bot" IS the user. Never set from webhook events.
        self.allow_self = allow_self

    async def handle(self, user: str, body: str, comment_id: int | None,
                     user_type: str = "User") -> dict[str, Any]:
        if is_bot_user(user, user_type) and not (self.allow_self and user == hidden.bot_login()):
            return {"ignored": "bot comment"}
        try:
            cmd = C.parse(body)
        except C.CommandError as exc:
            await self._reply(f"@{user} {exc}")
            return {"error": str(exc)}
        if cmd is None:
            return {"ignored": "no command"}

        rest = deps.rest_factory()
        try:
            role = await rest.permission(self.owner, self.repo, user)
            async with deps.github_factory(write=True) as gh:
                reader = GitHubReader(gh, self.owner, self.repo)
                writer = GitHubWriter(gh, rest, self.owner, self.repo)
                pr = await reader.pull_request(self.number)
                if not C.allowed(cmd.name, role, user == pr["author"]):
                    need = C.POLICY[cmd.name][0]
                    await writer.reply(self.number, f"@{user} `/ai-review {cmd.name}` requires **{need}** access "
                                                    f"(you have **{role}**).")
                    return {"denied": cmd.name, "role": role}
                if cmd.name == "help":
                    await writer.reply(self.number, C.HELP)
                    return {"ok": "help"}
                if cmd.name == "rerun":
                    return await self._rerun(writer, comment_id, user)

                comments = await reader.issue_comments(self.number)
                bot_id, st = hidden.find_bot_state(comments)
                if st is None:
                    await writer.reply(self.number, f"@{user} there is no AI review on this PR yet. "
                                                    "Comment `/ai-review rerun` to start one.")
                    return {"error": "no review state"}
                bot_body = next(c["body"] for c in comments if c["id"] == bot_id)
                if st.get("head_sha") != pr["head_sha"] and cmd.name != "explain":
                    await writer.reply(self.number, f"@{user} the review is for `{st.get('head_sha', '')[:7]}` "
                                                    f"but the PR is now at `{pr['head_sha'][:7]}`. "
                                                    "Comment `/ai-review rerun` first.")
                    return {"error": "stale review"}

                fn = {"publish": self._publish, "dismiss": self._dismiss,
                      "override": self._override, "explain": self._explain}[cmd.name]
                result = await fn(cmd, user, st, bot_body, pr, reader, writer)
                if result.get("body") is not None:
                    await writer.upsert_comment(self.number, result.pop("body"), bot_id)
                if result.get("gate"):
                    state, desc = result.pop("gate")
                    await writer.set_gate(pr["head_sha"], state, desc)
                if comment_id and not result.get("error"):
                    await writer.react(self.number, comment_id, "rocket")
                return result
        finally:
            await rest.aclose()

    async def _reply(self, text: str) -> None:
        async with deps.github_factory(write=True) as gh:
            await GitHubWriter(gh, None, self.owner, self.repo).reply(self.number, text)

    # ---- commands ----
    def _resolve(self, st: dict, ids: list[str]) -> tuple[list[dict], list[str]]:
        by_id = {f["id"]: f for f in st.get("findings", [])}
        return [by_id[i] for i in ids if i in by_id], [i for i in ids if i not in by_id]

    async def _publish(self, cmd, user, st, body, pr, reader, writer) -> dict:
        dismissed, published = set(st.get("dismissed", {})), st.setdefault("published", {})
        ids = [f["id"] for f in st["findings"]] if cmd.all else (cmd.ids or C.ticked(body))
        chosen, unknown = self._resolve(st, ids)
        chosen = [f for f in chosen if f["fp"] not in dismissed and f["fp"] not in published]
        if not chosen:
            hint = "Tick findings in the review comment, or use `/ai-review publish F1 F2` / `publish all`."
            msg = f"unknown id(s): {', '.join(unknown)}. " if unknown else "nothing new to publish. "
            await writer.reply(self.number, f"@{user} {msg}{hint}")
            return {"error": "nothing to publish"}
        event = "REQUEST_CHANGES" if any(f["sev"] in ("Critical", "High") for f in chosen) else "COMMENT"
        summary = (f"AI review: {len(chosen)} finding(s) published by @{user} "
                   f"({', '.join(f['id'] for f in chosen)}).")
        res = await writer.publish_review(self.number, pr["head_sha"],
                                          [{"id": f["id"], "path": f["path"], "line": f.get("line"),
                                            "start_line": f.get("line") if not f.get("end_line") else None,
                                            "body": inline_body(f)} for f in chosen if f.get("path")],
                                          summary, event)
        failed = {x["id"] for x in res["failed"]}
        for f in chosen:
            if f["id"] not in failed and f.get("path"):
                published[f["fp"]] = {"by": user}
                body = C.mark(body, f["id"], "✅ posted")
        body = C.audit(body, f"@{user} published {res['posted']} finding(s)"
                             + (f"; {len(failed)} failed ({', '.join(sorted(failed))})" if failed else ""))
        return {"ok": "publish", "posted": res["posted"], "failed": res["failed"], "event": res["event"],
                "body": C.with_state(body, st)}

    async def _dismiss(self, cmd, user, st, body, pr, reader, writer) -> dict:
        chosen, unknown = self._resolve(st, cmd.ids)
        if not chosen:
            await writer.reply(self.number, f"@{user} unknown finding id(s): {', '.join(unknown)}.")
            return {"error": "unknown id"}
        dismissed = st.setdefault("dismissed", {})
        for f in chosen:
            dismissed[f["fp"]] = {"by": user, "reason": cmd.reason}
            body = C.mark(body, f["id"], f"_dismissed by @{user}: {e_md(cmd.reason)}_", strike=True)
        body = C.audit(body, f"@{user} dismissed {', '.join(f['id'] for f in chosen)}: {e_md(cmd.reason)}")
        return {"ok": "dismiss", "ids": [f["id"] for f in chosen], "body": C.with_state(body, st),
                "gate": gate_from_state(st)}

    async def _override(self, cmd, user, st, body, pr, reader, writer) -> dict:
        st["override"] = {"by": user, "reason": cmd.reason, "sha": pr["head_sha"]}
        body = C.audit(body, f"@{user} overrode the merge gate: {e_md(cmd.reason)}")
        return {"ok": "override", "body": C.with_state(body, st), "gate": gate_from_state(st)}

    async def _explain(self, cmd, user, st, body, pr, reader, writer) -> dict:
        chosen, unknown = self._resolve(st, cmd.ids[:1])
        if not chosen:
            await writer.reply(self.number, f"@{user} unknown finding id: {', '.join(unknown)}.")
            return {"error": "unknown id"}
        f = chosen[0]
        code, window = "(code unavailable)", []
        if f.get("path") and (text := await reader.file_text(f["path"], st["head_sha"])):
            src = text.splitlines()
            line = f.get("line") or 1
            lo, hi = max(1, line - 10), min(len(src), line + 10)
            window = [(n, src[n - 1]) for n in range(lo, hi + 1)]
            code = "\n".join(f"{n:>5}{'>' if n == line else ' '} {t}" for n, t in window)
        # the model sees raw code: mask secrets in what it gets AND in what it says
        secret_vals = secrets.secret_values(window)
        code = secrets.redact(code, secret_vals) or code
        pool = self.pool or ModelPool.from_env()
        data = f"<pr_data>\n[{f['id']}] {f['sev']} {f.get('path')}:{f.get('line')} — {f['title']}\n" \
               f"Claim: {f.get('impact', '')}\nSuggested fix: {f.get('fix', '')}\nCode:\n{code}\n</pr_data>"
        req = LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text=data)])],
                         config=types.GenerateContentConfig(system_instruction=P.EXPLAIN))
        try:
            text = response_text(await pool.generate("explain", req)).strip()
        except (AllModelsFailed, BudgetExceeded):
            await writer.reply(self.number, f"@{user} the AI service is unavailable right now; try again later.")
            return {"error": "llm unavailable"}
        text = secrets.redact(text, secret_vals) or ""
        await writer.reply(self.number, f"@{user} **{f['id']} — {e_md(f['title'])}**\n\n{text[:3000]}\n\n"
                                        "<sub>AI explanation — verify before acting.</sub>")
        return {"ok": "explain", "id": f["id"]}

    async def _rerun(self, writer, comment_id, user: str) -> dict:
        """The review edits the proposal comment in place, usually far above the command in the
        thread, so always answer next to the command: a rerun takes minutes and must not look dead."""
        from ..__main__ import run_review
        if comment_id:
            await writer.react(self.number, comment_id, "eyes")
        st = await run_review(f"{self.owner}/{self.repo}#{self.number}", force=True, post=True, pool=self.pool)
        posted, result = st.get("posted") or {}, st.get("result") or {}
        if st.get("error") or not posted:
            reason = st.get("skip") or "the review did not complete"
            await writer.reply(self.number, f"@{user} re-review did not finish: {reason}. "
                                            "Nothing was changed; try `/ai-review rerun` again later.")
            return {"ok": "rerun", "error": reason}
        if st.get("skip"):           # e.g. closed / draft / docs-only: nothing was reviewed
            await writer.reply(self.number, f"@{user} re-review skipped: {st['skip']}.")
            return {"ok": "rerun", "error": None, "skipped": st["skip"]}
        sha = ((st.get("pr") or {}).get("head_sha") or "")[:7]
        link = (f"https://github.com/{self.owner}/{self.repo}/pull/{self.number}"
                f"#issuecomment-{posted['comment_id']}") if posted.get("comment_id") else "the review comment"
        score = f"score **{result['score']}/100**, " if result.get("score") is not None else ""
        await writer.reply(self.number, f"@{user} re-review done for `{sha}`: {score}gate **{posted.get('gate')}**, "
                                        f"{len(st.get('findings') or [])} finding(s). Updated review: {link}")
        if comment_id:
            await writer.react(self.number, comment_id, "rocket")
        return {"ok": "rerun", "error": None, "comment_id": posted.get("comment_id")}


def event_from_env() -> dict | None:
    """Parse the GitHub `issue_comment` event payload (GITHUB_EVENT_PATH)."""
    import json
    path = os.environ.get("GITHUB_EVENT_PATH")
    if not path or not os.path.exists(path):
        return None
    with open(path, encoding="utf-8") as fh:
        ev = json.load(fh)
    issue, comment = ev.get("issue") or {}, ev.get("comment") or {}
    if "pull_request" not in issue:
        return None   # comment on a plain issue, not a PR
    owner, repo = ev["repository"]["full_name"].split("/", 1)
    return {"owner": owner, "repo": repo, "number": issue["number"], "user": comment["user"]["login"],
            "user_type": comment["user"].get("type", "User"), "body": comment.get("body", ""),
            "comment_id": comment.get("id")}


__all__ = ["Handler", "GitHubError", "event_from_env", "gate_from_state", "inline_body"]
