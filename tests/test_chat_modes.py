"""Chat-triggered posting (draft vs automated from adk web), cost estimate, agent trace."""

import pytest
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types

from latest_ai_development.agent import build_pipeline
from latest_ai_development.models.pool import ModelPool, ProviderSpec, estimate_cost
from latest_ai_development.stages.base import deps

from .fake_llm import factory
from .fakes import FakeGitHub, FakeRest, base_world


@pytest.fixture
def chat(monkeypatch, tmp_path):
    w = base_world()
    monkeypatch.setattr(deps, "github_factory", lambda write=False: FakeGitHub(w, write=write))
    monkeypatch.setattr(deps, "rest_factory", lambda: FakeRest(w))
    monkeypatch.setenv("AI_REVIEW_OUT", str(tmp_path))
    for v in ("GITHUB_ACTIONS", "GITHUB_STEP_SUMMARY", "GITHUB_REPOSITORY", "AI_REVIEW_DEFAULT_REPO"):
        monkeypatch.delenv(v, raising=False)

    async def say(text, pool=None, llm=False):
        sessions = InMemorySessionService()
        runner = Runner(app_name="t", agent=build_pipeline(pool, llm=llm), session_service=sessions)
        s = await sessions.create_session(app_name="t", user_id="u")
        async for _ in runner.run_async(user_id="u", session_id=s.id,
                                        new_message=types.Content(role="user", parts=[types.Part(text=text)])):
            pass
        return (await sessions.get_session(app_name="t", user_id="u", session_id=s.id)).state
    return w, say


@pytest.mark.parametrize("msg,post,mode", [
    ("review https://github.com/acme/svc/pull/7", False, None),
    ("review acme/svc#7 and post it", True, None),
    ("review acme/svc#7, post the review to github", True, None),
    ("review acme/svc#7 in automated mode", True, "auto"),
    ("review acme/svc#7 mode=auto", True, "auto"),
    ("review acme/svc#7 --post", True, None),
    # must NOT post: casual words, the PR itself mentioning posting
    ("review acme/svc#7 — it changes the blog post endpoint", False, None),
    ("review acme/svc#7 (handles POST requests)", False, None),
])
async def test_chat_mode_phrases(chat, msg, post, mode):
    w, say = chat
    st = await say(msg)
    assert st["request"]["post"] is post and st["request"]["mode"] == mode
    assert bool(w.get("writes")) is post                        # only explicit phrases write to GitHub
    label = "Draft review" if not post else ("Automated review" if mode == "auto" else "Proposed review")
    assert f"Mode: **{label}**" in st["proposal_md"]


async def test_chat_automated_mode_publishes_high_and_critical(chat):
    w, say = chat
    st = await say("review acme/svc#7 in automated mode")
    assert st["posted"]["published"] >= 1 and w["reviews"][0]["state"] == "REQUEST_CHANGES"
    assert w["gate"][-1]["state"] == "failure"


def test_cost_estimate_uses_litellm_price_table():
    # gemini-3.5-flash list price: $1.50 / $9.00 per 1M tokens (LiteLLM bundled table)
    assert estimate_cost("gemini/gemini-3.5-flash", 1_000_000, 0) == pytest.approx(1.5)
    assert estimate_cost("gemini/gemini-3.5-flash", 0, 1_000_000) == pytest.approx(9.0)
    assert estimate_cost("groq/openai/gpt-oss-120b", 1_000_000, 1_000_000) == pytest.approx(0.75)
    assert estimate_cost("nonexistent/model-xyz", 10, 10) is None


async def test_trace_and_cost_in_report(chat):
    w, say = chat

    def script(role, req, model):
        if role == "triage":
            return {"summary": "s", "assign": {"correctness": ["app/db.py"], "security": ["app/db.py"],
                                               "maintainability": ["app/db.py"]}}
        if role == "verify":
            return {"verdicts": []}
        return {"findings": []}

    # real model ids so the price table applies; fake inner model
    spec = {"gemini": ProviderSpec(("gemini/gemini-3.5-flash",), 6000, 5, 100),
            "groq": ProviderSpec(("groq/openai/gpt-oss-120b",), 6000, 5, 100)}
    pool = ModelPool.from_env({"GEMINI_KEY_1": "g", "GROQ_KEY_1": "q"}, providers=spec,
                              inner_factory=factory(script, []))
    st = await say("review acme/svc#7", pool=pool, llm=True)
    u = st["llm_usage"]
    assert u["cost_usd"] > 0 and u["priced"] is True
    assert {c["role"] for c in u["calls_log"]} >= {"triage", "correctness", "security"}
    body = st["proposal_md"]
    assert "est. cost $" in body and "Agent trace (" in body
    for agent in ("ingest", "ci", "preanalysis", "triage", "correctness_reviewer", "security_reviewer",
                  "review_parse", "consolidate"):
        assert f"| `{agent}` |" in body, agent
    assert "| `test_gap_reviewer` | AI |" in body and "skipped (" in body   # skipped agents shown with reason
    # parallel reviewers start at the same offset
    rows = {r.split("|")[2].strip(" `"): r.split("|")[4].strip() for r in body.splitlines()
            if r.startswith("| ") and "_reviewer`" in r}
    assert len(set(rows.values())) <= 2


async def test_second_chat_message_gets_fresh_trace(chat):
    _, say = chat
    st = await say("review acme/svc#7")
    assert st["trace_ingest"]["end"] >= st["trace_ingest"]["start"]
    assert st.get("trace_triage") is None            # code-only run: no stale LLM trace entries
