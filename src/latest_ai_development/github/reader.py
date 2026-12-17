"""Typed, normalised reads over the MCP client.

The MCP server may return full REST objects or trimmed ones depending on version, so every
accessor tolerates both shapes. Keep shape knowledge here, nowhere else.
"""

from __future__ import annotations

import base64
import re
from typing import Any

from .mcp_client import GitHubClient, GitHubError

_FP = re.compile(r"<!-- ai-review:fp ([0-9a-f]{12}) -->")


def _get(d: Any, *paths: str, default: Any = None) -> Any:
    """First non-None value among dotted paths."""
    for path in paths:
        cur = d
        for part in path.split("."):
            cur = cur.get(part) if isinstance(cur, dict) else None
            if cur is None:
                break
        if cur is not None:
            return cur
    return default


def _as_list(data: Any, *keys: str) -> list:
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for k in keys:
            if isinstance(data.get(k), list):
                return data[k]
    return []


class GitHubReader:
    def __init__(self, client: GitHubClient, owner: str, repo: str):
        self.c, self.owner, self.repo = client, owner, repo

    async def _pr(self, number: int, method: str, **kw: Any) -> Any:
        return await self.c.call("pull_request_read", method=method, owner=self.owner,
                                 repo=self.repo, pullNumber=number, **kw)

    async def pull_request(self, number: int) -> dict:
        d = await self._pr(number, "get")
        if not isinstance(d, dict):
            raise GitHubError(f"unexpected PR payload: {type(d).__name__}")
        labels = [lbl.get("name") if isinstance(lbl, dict) else str(lbl) for lbl in d.get("labels") or []]
        return {
            "number": d.get("number", number),
            "title": d.get("title", ""),
            "body": d.get("body") or "",
            "state": d.get("state", ""),
            "draft": bool(d.get("draft")),
            "author": _get(d, "user.login", "author.login", "user", default=""),
            "author_type": _get(d, "user.type", default=""),
            "head_sha": _get(d, "head.sha", "head_sha", default=""),
            "head_ref": _get(d, "head.ref", "head_ref", default=""),
            "base_sha": _get(d, "base.sha", "base_sha", default=""),
            "base_ref": _get(d, "base.ref", "base_ref", default=""),
            "labels": [x for x in labels if x],
            "html_url": d.get("html_url", ""),
        }

    async def files(self, number: int, max_files: int) -> list[dict]:
        out: list[dict] = []
        page = 1
        while len(out) < max_files:
            batch = _as_list(await self._pr(number, "get_files", page=page, perPage=100), "files")
            for f in batch:
                out.append({
                    "path": f.get("filename") or f.get("path"),
                    "status": f.get("status", "modified"),
                    "additions": f.get("additions", 0),
                    "deletions": f.get("deletions", 0),
                    "patch": f.get("patch") or "",
                })
            if len(batch) < 100:
                break
            page += 1
        return out[:max_files]

    async def issue_comments(self, number: int) -> list[dict]:
        data = await self.c.call("issue_read", method="get_comments", owner=self.owner,
                                 repo=self.repo, issue_number=number, perPage=100)
        return [{"id": c.get("id"), "body": c.get("body") or "",
                 "author": _get(c, "user.login", default="")} for c in _as_list(data, "comments")]

    async def commits(self, number: int, limit: int = 50) -> list[dict]:
        data = await self._pr(number, "get_commits", perPage=min(limit, 100))
        out = []
        for c in _as_list(data, "commits")[:limit]:
            msg = _get(c, "message", "commit.message", default="") or ""
            out.append({"sha": (c.get("sha") or "")[:12], "message": msg.splitlines()[0][:160] if msg else "",
                        "author": _get(c, "author.name", "commit.author.name", "author.login", default="")})
        return out

    async def review_threads(self, number: int) -> list[dict]:
        """Inline review threads (GraphQL shape from MCP v2.3: review_threads[].comments[])."""
        data = await self._pr(number, "get_review_comments", perPage=100)
        out = []
        for t in _as_list(data, "review_threads", "threads"):
            comments = t.get("comments") or []
            if not comments:
                continue
            first = comments[0]
            full = first.get("body") or ""
            fp = _FP.search(full)
            out.append({
                "path": first.get("path"), "line": first.get("line") or first.get("original_line"),
                "author": first.get("author") if isinstance(first.get("author"), str)
                else _get(first, "author.login", "user.login", default=""),
                "body": full[:600], "replies": len(comments) - 1,
                "resolved": bool(t.get("is_resolved")), "outdated": bool(t.get("is_outdated")),
                "fp": fp[1] if fp else None,      # set on comments the bot itself published
            })
        return out

    async def file_text(self, path: str, ref: str) -> str | None:
        try:
            data = await self.c.call("get_file_contents", owner=self.owner, repo=self.repo,
                                     path=path, ref=ref)
        except GitHubError:
            return None
        if isinstance(data, str):
            return data
        if isinstance(data, dict) and isinstance(data.get("content"), str):
            if data.get("encoding") == "base64":
                return base64.b64decode(data["content"]).decode("utf-8", errors="replace")
            return data["content"]
        return None  # directory listing or binary

    async def list_dir(self, path: str, ref: str) -> list[dict]:
        try:
            data = await self.c.call("get_file_contents", owner=self.owner, repo=self.repo,
                                     path=path or "/", ref=ref)
        except GitHubError:
            return []
        return [{"path": e.get("path"), "type": e.get("type"), "size": e.get("size", 0)}
                for e in (data if isinstance(data, list) else []) if isinstance(e, dict)]

    async def check_runs(self, number: int) -> list[dict]:
        data = await self._pr(number, "get_check_runs")
        return [{"id": r.get("id"), "name": r.get("name", ""), "status": r.get("status", ""),
                 "conclusion": r.get("conclusion"), "details_url": r.get("details_url") or r.get("html_url") or ""}
                for r in _as_list(data, "check_runs", "checkRuns")]

    async def commit_statuses(self, number: int) -> list[dict]:
        """Combined commit status (e.g. Jenkins), normalised to the check-run shape. Readable with
        a fine-grained PAT's "Commit statuses: read" — unlike check runs, which PATs can't read."""
        data = await self._pr(number, "get_status")
        to_check = {"success": ("completed", "success"), "failure": ("completed", "failure"),
                    "error": ("completed", "failure"), "pending": ("in_progress", None)}
        out = []
        for s in _as_list(data, "statuses"):
            status, conclusion = to_check.get(s.get("state", ""), ("completed", None))
            out.append({"id": s.get("id"), "name": s.get("context", ""), "status": status,
                        "conclusion": conclusion, "source": "status"})
        return out

    async def ci_signals(self, number: int) -> tuple[list[dict], str | None]:
        """Check runs + commit statuses. Either source may be forbidden for the token in use;
        returns (signals, note-about-missing-source)."""
        signals, missing = [], []
        for name, fn in (("check runs", self.check_runs), ("commit statuses", self.commit_statuses)):
            try:
                signals += await fn(number)
            except GitHubError as exc:
                missing.append(f"{name}: {str(exc).split(':')[0][:80]}")
        if len(missing) == 2:
            raise GitHubError("; ".join(missing))
        return signals, ("; ".join(missing) or None)

    async def workflow_runs_for_sha(self, head_ref: str, head_sha: str) -> list[dict]:
        data = await self.c.call("actions_list", method="list_workflow_runs", owner=self.owner,
                                 repo=self.repo, perPage=50,
                                 workflow_runs_filter={"branch": head_ref})
        return [{"id": r.get("id"), "name": r.get("name", ""), "status": r.get("status", ""),
                 "conclusion": r.get("conclusion"), "event": r.get("event", "")}
                for r in _as_list(data, "workflow_runs") if r.get("head_sha") == head_sha]

    async def artifacts(self, run_id: int) -> list[dict]:
        data = await self.c.call("actions_list", method="list_workflow_run_artifacts",
                                 owner=self.owner, repo=self.repo, resource_id=str(run_id))
        return [{"id": a.get("id"), "name": a.get("name", ""), "expired": a.get("expired", False),
                 "size": a.get("size_in_bytes", 0)} for a in _as_list(data, "artifacts")]

    async def failed_job_logs(self, run_id: int, tail: int) -> list[dict]:
        data = await self.c.call("get_job_logs", owner=self.owner, repo=self.repo, run_id=run_id,
                                 failed_only=True, return_content=True, tail_lines=tail)
        jobs = _as_list(data, "logs", "jobs")
        if not jobs and isinstance(data, str):
            return [{"name": "failed jobs", "log_tail": data}]
        return [{"name": j.get("job_name") or j.get("name", "job"),
                 "log_tail": j.get("logs_content") or j.get("content") or j.get("logs") or ""}
                for j in jobs]
