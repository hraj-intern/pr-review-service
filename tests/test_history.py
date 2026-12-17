"""Ingestion of commits + existing review discussion, and how it is used."""

import pytest

from latest_ai_development.__main__ import run_command, run_review
from latest_ai_development.hitl import state as hidden
from latest_ai_development.models.pool import ModelPool, ProviderSpec
from latest_ai_development.stages.base import deps

from .fake_llm import factory
from .fakes import FakeGitHub, FakeRest, base_world


def thread(path, line, author, body, resolved=False, outdated=False):
    return {"id": "PRRT_x", "is_resolved": resolved, "is_outdated": outdated,
            "comments": [{"body": body, "path": path, "line": line, "author": author}], "total_count": 1}


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = base_world()
    w["permissions"] = {"bob": "write"}
    monkeypatch.setattr(deps, "github_factory", lambda write=False: FakeGitHub(w, write=write))
    monkeypatch.setattr(deps, "rest_factory", lambda: FakeRest(w))
    monkeypatch.setenv("AI_REVIEW_OUT", str(tmp_path))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return w


async def test_commits_and_threads_ingested_and_reported(world, monkeypatch):
    monkeypatch.setenv("AI_REVIEW_LLM", "0")
    world["threads"] = [thread("app/db.py", 8, "carol", "please use bind params here"),
                        thread("app/db.py", 26, "dave", "fixed?", resolved=True)]
    st = await run_review("acme/svc#7")
    assert st["commits"] == [{"sha": "a" * 12, "message": "feat: add user DB helpers", "author": "alice"}]
    assert [t["author"] for t in st["review_threads"]] == ["carol", "dave"]
    body = st["proposal_md"]
    assert "commits: 1" in body and "existing review threads: 1 open, 1 resolved" in body
    assert "feat: add user DB helpers" in body


async def test_history_outage_does_not_fail_review(world, monkeypatch):
    monkeypatch.setenv("AI_REVIEW_LLM", "0")
    world["fail_on"] = "pull_request_read:get_review_comments"
    orig = deps.github_factory
    monkeypatch.setattr(deps, "github_factory",
                        lambda write=False: FakeGitHub(world, write=write, fail_on=world["fail_on"]))
    st = await run_review("acme/svc#7")
    assert not st.get("error") and st["findings"] and st["review_threads"] == []
    deps.github_factory = orig


async def test_llm_prompts_get_commits_and_human_threads_only(world, monkeypatch):
    monkeypatch.delenv("AI_REVIEW_LLM", raising=False)
    world["threads"] = [
        thread("app/db.py", 8, "carol", "please use bind params here"),
        thread("app/db.py", 26, "dave", "old point", resolved=True),                       # resolved: no
        thread("app/db.py", 4, "hraj", "bot text <!-- ai-review:fp 0123456789ab -->"),     # bot: no
    ]
    log: list = []

    def script(role, req, model):
        return {"summary": "s", "assign": {"correctness": ["app/db.py"], "security": ["app/db.py"],
                                           "maintainability": ["app/db.py"]}} if role == "triage" else {"findings": []}

    pool = ModelPool.from_env({"GROQ_KEY_1": "q"}, providers={"groq": ProviderSpec(("groq/a",), 6000, 5, 100)},
                              inner_factory=factory(script, log))
    await run_review("acme/svc#7", pool=pool, llm=True)
    triage = next(c for c in log if c["role"] == "triage")["system"]
    assert "Commits:\n- feat: add user DB helpers" in triage
    corr = next(c for c in log if c["role"] == "correctness")["system"]
    assert "Already raised by human reviewers" in corr and "@carol: please use bind params" in corr
    assert "old point" not in corr and "bot text" not in corr


async def test_bot_comment_fingerprint_prevents_duplicate_publish_even_if_state_lost(world, monkeypatch):
    monkeypatch.setenv("AI_REVIEW_LLM", "0")
    st = await run_review("acme/svc#7", post=True)
    f1 = hidden.decode(st["proposal_md"])["findings"][0]
    # an inline comment for F1 exists on GitHub (published earlier), but hidden state forgot it
    world["threads"] = [thread(f1["path"], f1["line"], "bot", "x" * 900 + f"<!-- ai-review:fp {f1['fp']} -->")]
    world["pr"]["head"]["sha"] = "b" * 40
    world["contents"] = {("b" * 40, p): v for (_, p), v in world["contents"].items()}
    await run_review("acme/svc#7", post=True)
    res = await run_command({"owner": "acme", "repo": "svc", "number": 7, "user": "bob",
                             "body": "/ai-review publish F1", "comment_id": None})
    assert res["error"] == "nothing to publish" and not world.get("reviews")
