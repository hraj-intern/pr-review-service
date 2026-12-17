"""HTTP API (template contract): /health, /ready, /ask (draft vs auto), /resume."""

import pytest
from fastapi.testclient import TestClient

from latest_ai_development import main
from latest_ai_development.hitl import state as hidden

from .test_pipeline import world  # noqa: F401 — fixture


@pytest.fixture
def client(world, monkeypatch):  # noqa: F811
    monkeypatch.setenv("GITHUB_TOKEN", "x")
    monkeypatch.setenv("GITHUB_MCP_COMMAND", __file__)      # any existing path counts as "installed"
    with TestClient(main.app) as c:
        yield c


def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["status"] == "ok"


def test_ready_reports_checks_and_fails_without_token(client, monkeypatch):
    r = client.get("/ready")
    assert r.status_code == 200
    body = r.json()
    assert body["github_token"] and body["mcp_server"] and body["llm_provider"] == "key-pool"
    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert client.get("/ready").status_code == 503


def test_ask_draft_returns_report_and_writes_nothing(client, world):  # noqa: F811
    r = client.post("/ask", json={"pr": "https://github.com/acme/svc/pull/7"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "completed" and body["mode"] == "draft" and body["posted"] is False
    assert body["thread_id"] == "acme/svc#7" and body["pr"] == "https://github.com/acme/svc/pull/7"
    assert body["gate"] == "failure" and body["blocking"]
    assert {"id", "sev", "title", "path"} <= set(body["findings"][0])
    assert body["report_md"].startswith("## ") and "Draft review" in body["report_md"]
    assert not hidden._RX.search(body["report_md"])                 # bot state never leaks to callers
    assert "writes" not in world and "gate" not in world


def test_ask_draft_with_post_posts_proposal_only(client, world):  # noqa: F811
    r = client.post("/ask", json={"pr": "acme/svc#7", "post": True})
    body = r.json()
    assert body["posted"] is True and body["mode"] == "draft"
    assert world["gate"][-1]["state"] == "failure"
    assert not world.get("reviews")                                # nothing published inline


def test_ask_auto_publishes_inline(client, world):  # noqa: F811
    body = client.post("/ask", json={"pr": "acme/svc#7", "mode": "auto"}).json()
    assert body["posted"] is True and body["mode"] == "auto"
    assert any(rv["comments"] for rv in world.get("reviews", []))


def test_ask_rejects_bad_input(client):
    assert client.post("/ask", json={"pr": "not a pr"}).status_code == 422
    assert client.post("/ask", json={"pr": "acme/svc#7", "mode": "yolo"}).status_code == 422
    assert client.post("/ask", json={}).status_code == 422


def test_resume_is_off_by_default(client):
    assert client.post("/resume", json={"thread_id": "acme/svc#7", "value": "/ai-review help"}).status_code == 404


async def test_resume_requires_user_and_runs_command(world):  # noqa: F811
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as e:
        await main.resume(main.ResumeRequest(thread_id="acme/svc#7", value="/ai-review help"), None)
    assert e.value.status_code == 422
    out = await main.resume(main.ResumeRequest(thread_id="acme/svc#7", value="/ai-review help",
                                               context={"user": "alice"}), None)
    assert out["status"] == "completed" and out["thread_id"] == "acme/svc#7"
