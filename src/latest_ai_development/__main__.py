"""CLI / CI entry point.

    python -m latest_ai_development review --pr https://github.com/o/r/pull/1 [--mode propose|auto] [--force] [--post]
    python -m latest_ai_development review --pr 12            # uses GITHUB_REPOSITORY
    python -m latest_ai_development command                   # issue_comment event from GITHUB_EVENT_PATH
    python -m latest_ai_development command --pr o/r#1 --user alice --body "/ai-review publish"   # local

Without --post nothing is written to GitHub (local runs are read-only by default).
Exit codes: 0 = done (including fail-open on infra errors), 2 = bad input.
The merge gate is a commit status (ai-review/gate), not this process's exit code, so a quota
outage never blocks merges and maintainers can override it later.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any

from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from .agent import build_pipeline
from .github.pr_ref import PRRefError, parse_pr_ref

APP = "latest_ai_development"
STAGE_LOG_AUTHORS = {"ingest", "ci", "preanalysis", "triage_parse", "review_parse", "verify_apply",
                     "consolidate", "usage", "post"}


async def run_review(pr: str, mode: str | None = None, force: bool = False, *,
                     post: bool = False, pool=None, llm: bool | None = None) -> dict:
    ref = parse_pr_ref(pr, os.environ.get("GITHUB_REPOSITORY"))
    sessions = InMemorySessionService()
    session = await sessions.create_session(
        app_name=APP, user_id="ci",
        state={"request": {**ref.model_dump(), "origin": "cli", "mode": mode, "force": force, "post": post}})
    runner = Runner(app_name=APP, agent=build_pipeline(pool, llm=llm), session_service=sessions)
    msg = types.Content(role="user", parts=[types.Part(text=f"review {ref.slug}")])
    async for event in runner.run_async(user_id="ci", session_id=session.id, new_message=msg):
        # stage summaries only: raw model output may quote secrets from the diff (CI logs are public)
        if event.content and event.content.parts and event.author in STAGE_LOG_AUTHORS:
            text = "".join(p.text or "" for p in event.content.parts if not getattr(p, "thought", False))
            if text:
                print(f"[{event.author}] {text[:300]}", file=sys.stderr)
    final = await sessions.get_session(app_name=APP, user_id="ci", session_id=session.id)
    if final is None:     # in-memory session created above; can only vanish on an ADK bug
        raise RuntimeError("review session disappeared")
    return dict(final.state)


async def run_command(ev: dict, pool=None, allow_self: bool = False) -> dict:
    from .hitl.handler import Handler
    h = Handler(ev["owner"], ev["repo"], int(ev["number"]), pool=pool, allow_self=allow_self)
    return await h.handle(ev["user"], ev["body"], ev.get("comment_id"), ev.get("user_type", "User"))


def main(argv: list[str] | None = None) -> int:
    from .settings import bootstrap
    bootstrap()
    p = argparse.ArgumentParser(prog="latest_ai_development")
    sub = p.add_subparsers(dest="cmd", required=True)
    rv = sub.add_parser("review")
    rv.add_argument("--pr", required=True)
    rv.add_argument("--mode", choices=["propose", "auto"])
    rv.add_argument("--force", action="store_true")
    rv.add_argument("--post", action="store_true", help="post the proposal comment + merge gate to GitHub")
    cm = sub.add_parser("command")
    cm.add_argument("--pr", help="local testing: PR ref (otherwise GITHUB_EVENT_PATH is used)")
    cm.add_argument("--user")
    cm.add_argument("--body")
    cm.add_argument("--comment-id", type=int)
    args = p.parse_args(argv)

    try:
        if args.cmd == "command":
            from .hitl.handler import event_from_env
            ev: dict[str, Any] | None
            if args.pr:
                ref = parse_pr_ref(args.pr, os.environ.get("GITHUB_REPOSITORY"))
                ev = {"owner": ref.owner, "repo": ref.repo, "number": ref.number, "user": args.user,
                      "body": args.body or "", "comment_id": args.comment_id}
            elif (ev := event_from_env()) is None:
                print("no PR comment event found (GITHUB_EVENT_PATH)", file=sys.stderr)
                return 0
            print(json.dumps(asyncio.run(run_command(ev, allow_self=bool(args.pr))), default=str))
            return 0
        state = asyncio.run(run_review(args.pr, args.mode, args.force, post=args.post))
    except PRRefError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if state.get("error"):
        print(f"warning: review incomplete — {state.get('skip')}", file=sys.stderr)
    print(state.get("proposal_md") or f"skipped: {state.get('skip')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
