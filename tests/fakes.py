"""Offline fakes for the GitHub MCP client and REST helper + a realistic PR fixture.

The fixture PR plants known issues so tests assert real detection, not just "no crash":
hard-coded AWS key, SQL f-string, bare except, block copied from existing code, unused import,
skipped test, ignored lockfile, uncovered changed lines.
"""

from __future__ import annotations

import copy
import posixpath
from typing import Any

from latest_ai_development.github.mcp_client import READ_TOOLS, WRITE_TOOLS, GitHubError

HEAD, BASE = "a" * 40, "b" * 40
AWS_KEY = "AKIAIOSFODNN7EXAMPLQ"   # synthetic, matches the provider pattern

UTILS_PY = """\
def normalise_rows(rows):
    result = []
    for row in rows:
        name = row.get("name", "").strip().lower()
        email = row.get("email", "").strip().lower()
        if not name or not email:
            continue
        result.append({"name": name, "email": email})
    return result
"""

DB_PY = f"""\
import os
import json

AWS_ACCESS_KEY_ID = "{AWS_KEY}"


def find_user(cursor, user_id):
    cursor.execute(f"SELECT * FROM users WHERE id = {{user_id}}")
    return cursor.fetchone()


def load_users(rows):
    result = []
    for row in rows:
        name = row.get("name", "").strip().lower()
        email = row.get("email", "").strip().lower()
        if not name or not email:
            continue
        result.append({{"name": name, "email": email}})
    return result


def safe_div(a, b):
    try:
        return a / b
    except:
        pass
"""


def _patch_for_new_file(text: str) -> str:
    lines = text.splitlines()
    return f"@@ -0,0 +1,{len(lines)} @@\n" + "\n".join("+" + ln for ln in lines)


TEST_PY = "import pytest\n\n\n@pytest.mark.skip\ndef test_find_user():\n    assert True\n"

LCOV = """\
TN:
SF:/home/runner/work/svc/svc/app/db.py
DA:1,1
DA:2,1
DA:4,1
DA:7,1
DA:8,0
DA:9,0
DA:12,1
DA:13,1
DA:14,1
DA:15,1
DA:16,1
DA:17,1
DA:18,0
DA:19,1
DA:20,1
DA:23,1
DA:24,1
DA:25,1
DA:26,0
DA:27,0
end_of_record
"""


def base_world() -> dict[str, Any]:
    return {
        "pr": {"number": 7, "title": "Add user lookup", "body": "Adds DB helpers", "state": "open",
               "draft": False, "user": {"login": "alice", "type": "User"},
               "head": {"sha": HEAD, "ref": "feature/users"}, "base": {"sha": BASE, "ref": "main"},
               "labels": [], "html_url": "https://github.com/acme/svc/pull/7"},
        "files": [
            {"filename": "app/db.py", "status": "added", "additions": DB_PY.count("\n"), "deletions": 0,
             "patch": _patch_for_new_file(DB_PY)},
            {"filename": "tests/test_db.py", "status": "added", "additions": TEST_PY.count("\n"),
             "deletions": 0, "patch": _patch_for_new_file(TEST_PY)},
            {"filename": "package-lock.json", "status": "modified", "additions": 400, "deletions": 380,
             "patch": "@@ -1,1 +1,1 @@\n-{}\n+{\"x\":1}"},
        ],
        "contents": {(HEAD, "app/db.py"): DB_PY, (HEAD, "app/utils.py"): UTILS_PY,
                     (HEAD, "tests/test_db.py"): TEST_PY},
        "comments": [],
        "check_runs": [{"id": 1, "name": "tests", "status": "completed", "conclusion": "success"},
                       {"id": 2, "name": "ai-review", "status": "in_progress", "conclusion": None}],
        "runs": [{"id": 99, "name": "CI", "status": "completed", "conclusion": "success",
                  "head_sha": HEAD, "event": "pull_request"},
                 {"id": 98, "name": "CI", "status": "completed", "conclusion": "success",
                  "head_sha": "c" * 40, "event": "pull_request"}],
        "artifacts": {99: [{"id": 5, "name": "coverage-report", "expired": False, "size_in_bytes": 900}]},
        "artifact_files": {5: {"coverage/lcov.info": LCOV.encode(), "coverage/index.html": b"<html/>"}},
        "job_logs": {},
    }


class FakeGitHub:
    """Implements the MCP client surface (`async with` + `call`) over an in-memory world."""

    def __init__(self, world: dict[str, Any], *, write: bool = False, fail_on: str | None = None):
        self.w, self.write, self.fail_on = world, write, fail_on
        self.calls: list[tuple[str, dict]] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def call(self, tool: str, **args: Any) -> Any:
        allowed = READ_TOOLS | (WRITE_TOOLS if self.write else frozenset())
        if tool not in allowed:
            raise GitHubError(f"tool {tool!r} not permitted")
        self.calls.append((tool, args))
        method = args.get("method")
        if self.fail_on in (tool, f"{tool}:{method}"):
            raise GitHubError("simulated outage")
        w = self.w
        if tool == "pull_request_read":
            if method == "get":
                return copy.deepcopy(w["pr"])
            if method == "get_files":
                page, per = args.get("page", 1), args.get("perPage", 30)
                return copy.deepcopy(w["files"][(page - 1) * per: page * per])
            if method == "get_check_runs":
                return {"total_count": len(w["check_runs"]), "check_runs": copy.deepcopy(w["check_runs"])}
            if method == "get_status":
                sts = w.get("statuses", [])
                return {"state": "pending" if not sts else sts[0]["state"], "statuses": copy.deepcopy(sts)}
            if method == "get_commits":     # shape captured from github-mcp-server v2.3.0
                return copy.deepcopy(w.get("commits", [{"sha": HEAD, "message": "feat: add user DB helpers\n\nbody",
                                                        "author": {"name": "alice"}}]))
            if method == "get_review_comments":
                return {"review_threads": copy.deepcopy(w.get("threads", [])), "totalCount": len(w.get("threads", []))}
        if tool == "issue_read" and method == "get_comments":
            return copy.deepcopy(w["comments"])
        if tool == "get_file_contents":
            ref, path = args.get("ref"), args["path"].strip("/")
            key = (ref, path)
            if key in w["contents"]:
                return w["contents"][key]
            children = [p for (r, p) in w["contents"] if r == ref and posixpath.dirname(p) == path]
            if children:
                return [{"path": p, "type": "file", "size": len(w["contents"][(ref, p)])} for p in children]
            raise GitHubError("404 Not Found")
        if tool == "actions_list" and method == "list_workflow_runs":
            return {"total_count": len(w["runs"]), "workflow_runs": copy.deepcopy(w["runs"])}
        if tool == "actions_list" and method == "list_workflow_run_artifacts":
            arts = w["artifacts"].get(int(args["resource_id"]), [])
            return {"total_count": len(arts), "artifacts": copy.deepcopy(arts)}
        if tool == "get_job_logs":
            return w["job_logs"].get(args.get("run_id"), {"logs": []})
        if tool in WRITE_TOOLS:
            return self._write(tool, method, args)
        raise GitHubError(f"fake: unhandled {tool} {method}")

    def _write(self, tool: str, method: str | None, a: dict) -> Any:
        from latest_ai_development.hitl.state import bot_login
        w = self.w
        w.setdefault("writes", []).append((tool, method, {k: v for k, v in a.items() if k != "body"}))
        if tool == "add_issue_comment":
            if a.get("reaction"):
                w.setdefault("reactions", []).append((a.get("comment_id"), a["reaction"]))
                return {"ok": True}
            cid = 1000 + len(w["comments"])
            w["comments"].append({"id": cid, "user": {"login": bot_login()}, "body": a["body"]})
            return {"id": cid}
        if tool == "update_issue_comment":
            c = next(c for c in w["comments"] if c["id"] == a["comment_id"])
            c["body"] = a["body"]
            return {"id": c["id"]}
        reviews = w.setdefault("reviews", [])
        if tool == "pull_request_review_write":
            pending = next((r for r in reviews if r["state"] == "PENDING"), None)
            if method == "create":
                if pending:
                    raise GitHubError("422 user can only have one pending review per pull request")
                reviews.append({"state": "PENDING", "commit": a.get("commitID"), "comments": []})
                return {"ok": True}
            if method == "delete_pending":
                if pending:
                    reviews.remove(pending)
                return {"ok": True}
            if method == "submit_pending":
                if w.get("reject_request_changes") and a.get("event") == "REQUEST_CHANGES":
                    raise GitHubError("422 Can not request changes on your own pull request")
                pending.update(state=a["event"], body=a.get("body"))
                return {"ok": True}
        if tool == "add_comment_to_pending_review":
            pending = next(r for r in reviews if r["state"] == "PENDING")
            if a.get("line") is not None and a["line"] in w.get("bad_lines", set()):
                raise GitHubError("422 line must be part of the diff")
            pending["comments"].append({k: a.get(k) for k in ("path", "line", "subjectType", "body", "startLine")})
            return {"ok": True}
        raise GitHubError(f"fake: unhandled write {tool} {method}")


class FakeRest:
    def __init__(self, world: dict[str, Any]):
        self.w = world
        self.statuses: list[dict] = []

    async def aclose(self):
        return None

    async def artifact_files(self, owner, repo, artifact_id, name_filter=lambda n: True):
        return {k: v for k, v in self.w["artifact_files"].get(artifact_id, {}).items() if name_filter(k)}

    async def set_status(self, owner, repo, sha, state, description, context="ai-review/gate", target_url=None):
        self.w.setdefault("gate", []).append({"sha": sha, "state": state, "description": description,
                                              "context": context})

    async def status_contexts(self, owner, repo, ref):
        return list(self.w.get("base_status_contexts", []))

    async def permission(self, owner, repo, user):
        return self.w.get("permissions", {}).get(user, "read")
