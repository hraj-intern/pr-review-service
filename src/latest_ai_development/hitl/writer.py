"""The ONLY place that writes to GitHub. Every write is a deliberate, typed method — the LLM
never chooses write tools, and some actions are refused here regardless of the caller:
the bot never approves, and never touches anything but its own comment, its reviews and its
own commit-status context.
"""

from __future__ import annotations

import contextlib
from typing import Any

from ..github.mcp_client import GitHubClient, GitHubError

ALLOWED_REVIEW_EVENTS = {"COMMENT", "REQUEST_CHANGES"}   # never APPROVE: merge approval is human
GATE_CONTEXT = "ai-review/gate"


class GitHubWriter:
    def __init__(self, client: GitHubClient, rest: Any, owner: str, repo: str):
        self.c, self.rest, self.owner, self.repo = client, rest, owner, repo

    def _base(self) -> dict:
        return {"owner": self.owner, "repo": self.repo}

    # ---- conversation comments ----
    async def upsert_comment(self, number: int, body: str, comment_id: int | None) -> int | None:
        if comment_id:
            data = await self.c.call("update_issue_comment", **self._base(), comment_id=comment_id, body=body)
            return comment_id if data is not None else comment_id
        data = await self.c.call("add_issue_comment", **self._base(), issue_number=number, body=body)
        return _id(data)

    async def reply(self, number: int, body: str) -> None:
        await self.c.call("add_issue_comment", **self._base(), issue_number=number, body=body)

    async def react(self, number: int, comment_id: int, reaction: str) -> None:
        # acknowledgement only; never fail a command over a reaction
        with contextlib.suppress(GitHubError):
            await self.c.call("add_issue_comment", **self._base(), issue_number=number,
                              comment_id=comment_id, reaction=reaction)

    # ---- merge gate ----
    async def set_gate(self, sha: str, state: str, description: str) -> None:
        assert state in ("success", "failure", "pending", "error"), state
        await self.rest.set_status(self.owner, self.repo, sha, state, description, context=GATE_CONTEXT)

    # ---- inline review ----
    async def publish_review(self, number: int, commit_sha: str, comments: list[dict],
                             body: str, event: str) -> dict:
        """One review with inline comments. Pending review -> comments -> submit, so the PR
        author gets a single notification. Returns {"posted": n, "failed": [...], "event": e}."""
        if event not in ALLOWED_REVIEW_EVENTS:
            raise GitHubError(f"review event {event!r} is not allowed for the bot")
        base = {**self._base(), "pullNumber": number}
        try:
            await self.c.call("pull_request_review_write", method="create", commitID=commit_sha, **base)
        except GitHubError as exc:
            if "pending" not in str(exc).lower():
                raise
            # a stale pending review from a crashed run blocks new ones: clear it and retry
            await self.c.call("pull_request_review_write", method="delete_pending", **base)
            await self.c.call("pull_request_review_write", method="create", commitID=commit_sha, **base)

        posted, failed = 0, []
        for cm in comments:
            args = {**base, "path": cm["path"], "body": cm["body"]}
            if cm.get("line"):
                args.update(line=cm["line"], side="RIGHT", subjectType="LINE")
                if cm.get("start_line") and cm["start_line"] < cm["line"]:
                    args.update(startLine=cm["start_line"], startSide="RIGHT")
            else:
                args.update(subjectType="FILE")
            try:
                await self.c.call("add_comment_to_pending_review", **args)
                posted += 1
            except GitHubError as exc:
                failed.append({"id": cm.get("id"), "error": str(exc)[:200]})

        if posted == 0:
            await self.c.call("pull_request_review_write", method="delete_pending", **base)
            return {"posted": 0, "failed": failed, "event": None}
        try:
            await self.c.call("pull_request_review_write", method="submit_pending", body=body, event=event, **base)
        except GitHubError as exc:
            # GitHub rejects REQUEST_CHANGES on your own PR (e.g. local runs with the author's PAT)
            if event != "COMMENT" and ("own pull request" in str(exc).lower() or "422" in str(exc)):
                event = "COMMENT"
                await self.c.call("pull_request_review_write", method="submit_pending", body=body,
                                  event=event, **base)
            else:
                raise
        return {"posted": posted, "failed": failed, "event": event}


def _id(data: Any) -> int | None:
    if isinstance(data, dict):
        v = data.get("id")
        return int(v) if isinstance(v, int | str) and str(v).isdigit() else None
    return None
