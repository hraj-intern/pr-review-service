"""The agent itself (not just the CLI) takes a PR URL or ID — as a user would in `adk web`/`adk run`."""

import pytest
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from latest_ai_development.agent import build_pipeline
from latest_ai_development.stages.base import deps

from .fakes import FakeGitHub, FakeRest, base_world


@pytest.fixture
def chat(monkeypatch, tmp_path):
    w = base_world()
    w["pr_by_number"] = {}
    monkeypatch.setattr(deps, "github_factory", lambda write=False: FakeGitHub(w, write=write))
    monkeypatch.setattr(deps, "rest_factory", lambda: FakeRest(w))
    monkeypatch.setenv("AI_REVIEW_OUT", str(tmp_path))
    for var in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_REPOSITORY", "AI_REVIEW_DEFAULT_REPO"):
        monkeypatch.delenv(var, raising=False)
    sessions = InMemorySessionService()
    runner = Runner(app_name="t", agent=build_pipeline(llm=False), session_service=sessions)

    async def say(text, session=None):
        session = session or await sessions.create_session(app_name="t", user_id="u")
        out = []
        async for ev in runner.run_async(user_id="u", session_id=session.id,
                                         new_message=types.Content(role="user", parts=[types.Part(text=text)])):
            if ev.content and ev.content.parts and ev.content.parts[0].text:
                out.append((ev.author, ev.content.parts[0].text))
        st = (await sessions.get_session(app_name="t", user_id="u", session_id=session.id)).state
        return session, out, st

    return w, say


@pytest.mark.parametrize("msg", [
    "https://github.com/acme/svc/pull/7",
    "Can you review https://github.com/acme/svc/pull/7/files please?",
    "review acme/svc#7",
])
async def test_agent_accepts_pr_url_or_ref(chat, msg):
    _, say = chat
    _, out, st = await say(msg)
    assert (st["request"]["owner"], st["request"]["repo"], st["request"]["number"]) == ("acme", "svc", 7)
    reply = dict(out)["render"]
    assert reply.startswith("## 🤖 AI Review") and "ai-review:state" not in reply   # no raw state in chat
    assert st["request"]["post"] is False                                          # chat never posts


async def test_bare_pr_id_uses_default_repo(chat, monkeypatch):
    _, say = chat
    monkeypatch.setenv("AI_REVIEW_DEFAULT_REPO", "acme/svc")
    _, _, st = await say("please review PR #7")
    assert st["request"]["number"] == 7 and st["findings"]


async def test_bare_id_without_repo_gives_usage_help(chat):
    _, say = chat
    _, out, st = await say("review 7")
    assert "no PR reference" in st["skip"] and "no default repository" in st["skip"]
    assert "https://github.com/owner/repo/pull/12" in dict(out)["ingest"]


async def test_second_pr_in_same_chat_is_a_fresh_review(chat):
    w, say = chat
    session, _, st1 = await say("https://github.com/acme/svc/pull/7")
    assert st1["findings"]
    # second message: a bare id resolves against the repo from this conversation, and no state leaks
    w["pr"]["draft"] = True
    _, out2, st2 = await say("now #7 again", session)
    assert st2["skip"] == "draft PR" and st2["findings"] is None and st2["code_findings"] is None
    w["pr"]["draft"] = False
    _, _, st3 = await say("and #7 once more", session)
    assert st3["skip"] is None and st3["findings"]


async def test_unknown_pr_reports_error_in_chat(chat):
    w, say = chat
    from latest_ai_development.github.mcp_client import GitHubError
    w["pr"] = None   # FakeGitHub returns None -> reader raises

    async def fail(*a, **k):
        raise GitHubError("failed to get pull request: 404 Not Found")
    import latest_ai_development.github.reader as R
    orig = R.GitHubReader.pull_request
    R.GitHubReader.pull_request = fail
    try:
        _, out, st = await say("https://github.com/acme/svc/pull/999")
    finally:
        R.GitHubReader.pull_request = orig
    assert st["error"] and "404" in dict(out)["ingest"]
