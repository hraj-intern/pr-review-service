import json

import pytest

from latest_ai_development.__main__ import run_command, run_review
from latest_ai_development.github.mcp_client import GitHubError
from latest_ai_development.hitl import commands as C
from latest_ai_development.hitl import state as hidden
from latest_ai_development.hitl.writer import GitHubWriter
from latest_ai_development.models.pool import ModelPool, ProviderSpec
from latest_ai_development.stages.base import deps

from .fake_llm import factory
from .fakes import AWS_KEY, HEAD, FakeGitHub, FakeRest, base_world

OWNER_REPO = "acme/svc#7"


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = base_world()
    w["permissions"] = {"alice": "read", "bob": "write", "maya": "maintain"}   # alice = PR author
    monkeypatch.setattr(deps, "github_factory", lambda write=False: FakeGitHub(w, write=write))
    monkeypatch.setattr(deps, "rest_factory", lambda: FakeRest(w))
    monkeypatch.setenv("AI_REVIEW_OUT", str(tmp_path))
    monkeypatch.setenv("AI_REVIEW_LLM", "0")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    return w


async def posted(world):
    st = await run_review(OWNER_REPO, post=True)
    bot = [c for c in world["comments"] if c["user"]["login"] == hidden.bot_login()]
    return st, bot


async def cmd(world, user, body, comment_id=555, pool=None):
    return await run_command({"owner": "acme", "repo": "svc", "number": 7, "user": user, "body": body,
                              "comment_id": comment_id}, pool=pool)


def bot_comment(world):
    return next(c for c in world["comments"] if c["user"]["login"] == hidden.bot_login()
                and hidden.decode(c["body"]))


def tick(world, *ids):
    c = bot_comment(world)
    for i in ids:
        c["body"] = c["body"].replace(f"- [ ] **{i}**", f"- [x] **{i}**")


def find(st_hidden, rule_prefix):
    return next(f for f in st_hidden["findings"] if f["title"].startswith(rule_prefix))


# ---------- parsing / policy (pure) ----------
@pytest.mark.parametrize("body,name,ids,all_,reason", [
    ("/ai-review publish", "publish", [], False, ""),
    ("LGTM mostly\n/ai-review publish F1, F3", "publish", ["F1", "F3"], False, ""),
    ("/ai-review publish all", "publish", [], True, ""),
    ("/AI-REVIEW dismiss f2 test fixture, not real", "dismiss", ["F2"], False, "test fixture, not real"),
    ("/ai-review override hotfix approved by lead", "override", [], False, "hotfix approved by lead"),
    ("/ai-review explain F4", "explain", ["F4"], False, ""),
])
def test_parse(body, name, ids, all_, reason):
    c = C.parse(body)
    assert (c.name, c.ids, c.all, c.reason) == (name, ids, all_, reason)


@pytest.mark.parametrize("body,err", [
    ("/ai-review approve", "Unknown command"), ("/ai-review dismiss F1", "needs a reason"),
    ("/ai-review dismiss because", "needs a finding id"), ("/ai-review override", "needs a reason"),
])
def test_parse_errors(body, err):
    with pytest.raises(C.CommandError, match=err):
        C.parse(body)


def test_parse_ignores_plain_comments():
    assert C.parse("Looks good, thanks! ai-review is neat") is None


@pytest.mark.parametrize("cmd_,role,author,ok", [
    ("publish", "write", False, True), ("publish", "read", False, False), ("publish", "read", True, True),
    ("override", "write", False, False), ("override", "maintain", False, True),
    ("override", "admin", True, True), ("override", "read", True, False),     # author can't self-unblock
    ("explain", "read", False, True), ("rerun", "none", False, False),
])
def test_permission_policy(cmd_, role, author, ok):
    assert C.allowed(cmd_, role, author) is ok


def test_body_edits():
    body = "<!-- ai-review:state e30= -->\n- [x] **F1** `High` a\n- [ ] **F2** `Low` b\n<sub>footer</sub>"
    assert C.ticked(body) == ["F1"]
    b = C.mark(body, "F2", "_dismissed_", strike=True)
    assert "- [ ] **F2** ~~`Low` b~~ — _dismissed_" in b and C.mark(b, "F2", "_dismissed_", strike=True) == b
    b = C.audit(C.audit(b, "one"), "two")
    assert b.index("- one") < b.index("- two") < b.index("<sub>footer")
    st = hidden.decode(C.with_state(b, {"head_sha": "x"}))
    assert st["head_sha"] == "x"


async def test_writer_refuses_approve():
    w = GitHubWriter(FakeGitHub(base_world(), write=True), None, "acme", "svc")
    with pytest.raises(GitHubError, match="not allowed"):
        await w.publish_review(7, HEAD, [], "x", "APPROVE")


# ---------- posting ----------
async def test_review_without_post_writes_nothing(world):
    await run_review(OWNER_REPO)
    assert not world.get("writes") and not world.get("gate")


async def test_post_creates_one_comment_and_gate_then_updates_in_place(world):
    st, bot = await posted(world)
    assert len(bot) == 1 and st["posted"]["comment_id"] == bot[0]["id"]
    assert world["gate"][-1]["state"] == "failure" and world["gate"][-1]["sha"] == HEAD   # AWS key = Critical
    assert AWS_KEY not in bot[0]["body"]
    # new commit -> same comment updated, not a second one
    world["pr"]["head"]["sha"] = "d" * 40
    world["contents"] = {("d" * 40, p): v for (_, p), v in world["contents"].items()}
    await run_review(OWNER_REPO, post=True)
    bot2 = [c for c in world["comments"] if c["user"]["login"] == hidden.bot_login()]
    assert len(bot2) == 1 and hidden.decode(bot2[0]["body"])["head_sha"] == "d" * 40
    # same commit again -> skipped, nothing re-posted
    n = len(world["writes"])
    await run_review(OWNER_REPO, post=True)
    assert len(world["writes"]) == n


# ---------- publish ----------
async def test_publish_ticked_findings_as_one_review(world):
    await posted(world)
    tick(world, "F1", "F2")
    res = await cmd(world, "bob", "/ai-review publish")
    assert res["ok"] == "publish" and res["posted"] == 2 and res["event"] == "REQUEST_CHANGES"
    [review] = world["reviews"]
    assert review["state"] == "REQUEST_CHANGES" and review["commit"] == HEAD
    assert all("<!-- ai-review:fp " in c["body"] for c in review["comments"])
    assert all(AWS_KEY not in c["body"] for c in review["comments"])
    body = bot_comment(world)["body"]
    assert "**F1**" in body and "✅ posted" in body and "@bob published 2 finding(s)" in body
    st = hidden.decode(body)
    assert len(st["published"]) == 2
    assert (555, "rocket") in world["reactions"]
    # publishing again does not duplicate
    res2 = await cmd(world, "bob", "/ai-review publish F1 F2")
    assert res2["error"] == "nothing to publish" and len(world["reviews"]) == 1


async def test_publish_by_ids_falls_back_to_comment_event_on_own_pr(world):
    await posted(world)
    world["reject_request_changes"] = True
    res = await cmd(world, "alice", "/ai-review publish F1")          # author, read role
    assert res["posted"] == 1 and res["event"] == "COMMENT"


async def test_publish_file_level_and_partial_failures(world):
    await posted(world)
    c = bot_comment(world)
    h = hidden.decode(c["body"])
    lined = [f for f in h["findings"] if f.get("path") and f.get("line")]
    no_line, with_line = lined[0], lined[1]
    no_line["line"] = None             # as for a finding whose line fell outside the diff
    c["body"] = C.with_state(c["body"], h)
    world["bad_lines"] = {with_line["line"]}
    res = await cmd(world, "bob", f"/ai-review publish {no_line['id']} {with_line['id']}")
    assert res["posted"] == 1 and [x["id"] for x in res["failed"]] == [with_line["id"]]
    assert world["reviews"][0]["comments"][0]["subjectType"] == "FILE"
    st2 = hidden.decode(bot_comment(world)["body"])
    assert with_line["fp"] not in st2["published"]                   # failed one can be retried


async def test_stale_pending_review_is_cleared(world):
    await posted(world)
    world["reviews"] = [{"state": "PENDING", "commit": "old", "comments": []}]
    res = await cmd(world, "bob", "/ai-review publish F1")
    assert res["posted"] == 1 and [r["state"] for r in world["reviews"]] == ["REQUEST_CHANGES"]


# ---------- dismiss / override / gate ----------
async def test_dismissing_the_only_blocker_unblocks_gate(world):
    await posted(world)
    st = hidden.decode(bot_comment(world)["body"])
    blocker = st["blocking"][0]
    res = await cmd(world, "bob", f"/ai-review dismiss {blocker} synthetic key in fixture")
    assert res["ok"] == "dismiss" and world["gate"][-1]["state"] == "success"
    body = bot_comment(world)["body"]
    assert f"**{blocker}** ~~" in body and "dismissed by @bob" in body
    # dismissal survives a re-review of a new commit (finding not raised again)
    world["pr"]["head"]["sha"] = "e" * 40
    world["contents"] = {("e" * 40, p): v for (_, p), v in world["contents"].items()}
    st2 = await run_review(OWNER_REPO, post=True)
    assert "secret/aws-access-key" not in {f["rule"] for f in st2["findings"]}
    assert world["gate"][-1]["state"] == "success"


async def test_override_requires_maintainer_and_is_audited(world):
    await posted(world)
    res = await cmd(world, "bob", "/ai-review override ship it")
    assert res == {"denied": "override", "role": "write"}
    assert "requires **maintain** access" in world["comments"][-1]["body"]
    assert world["gate"][-1]["state"] == "failure"
    res = await cmd(world, "maya", "/ai-review override hotfix, key rotated already")
    assert res["ok"] == "override" and world["gate"][-1]["state"] == "success"
    assert "Overridden by @maya" in world["gate"][-1]["description"]
    assert "@maya overrode the merge gate" in bot_comment(world)["body"]


async def test_override_does_not_carry_to_new_commit(world):
    await posted(world)
    await cmd(world, "maya", "/ai-review override hotfix")
    world["pr"]["head"]["sha"] = "f" * 40
    world["contents"] = {("f" * 40, p): v for (_, p), v in world["contents"].items()}
    await run_review(OWNER_REPO, post=True)
    assert world["gate"][-1] == {"sha": "f" * 40, "state": "failure", "context": "ai-review/gate",
                                 "description": world["gate"][-1]["description"]}


# ---------- refusals / trust ----------
async def test_read_user_cannot_publish(world):
    await posted(world)
    world["permissions"]["carol"] = "read"
    res = await cmd(world, "carol", "/ai-review publish all")
    assert res["denied"] == "publish" and not world.get("reviews")


async def test_stale_review_refused(world):
    await posted(world)
    world["pr"]["head"]["sha"] = "9" * 40
    res = await cmd(world, "bob", "/ai-review publish all")
    assert res["error"] == "stale review" and "rerun" in world["comments"][-1]["body"]


async def test_forged_state_comment_is_not_trusted(world):
    forged = hidden.encode({"head_sha": HEAD, "findings": [{"id": "F1", "fp": "x", "sev": "Low", "title": "t",
                                                           "path": "app/db.py", "line": 1}], "blocking": []})
    world["comments"] = [{"id": 9, "user": {"login": "mallory"}, "body": forged + "\n- [x] **F1**"}]
    res = await cmd(world, "bob", "/ai-review publish")
    assert res["error"] == "no review state" and not world.get("reviews")


async def test_bot_and_plain_comments_ignored(world):
    assert (await cmd(world, hidden.bot_login(), "/ai-review publish all"))["ignored"] == "bot comment"
    assert (await cmd(world, "dependabot[bot]", "/ai-review rerun"))["ignored"] == "bot comment"
    assert (await cmd(world, "bob", "thanks!"))["ignored"] == "no command"
    assert not world.get("writes")


async def test_bad_command_gets_helpful_reply(world):
    res = await cmd(world, "bob", "/ai-review dismiss F1")
    assert "needs a reason" in res["error"] and "needs a reason" in world["comments"][-1]["body"]


async def test_help_and_rerun(world):
    await cmd(world, "bob", "/ai-review help")
    assert "/ai-review dismiss" in world["comments"][-1]["body"]
    res = await cmd(world, "bob", "/ai-review rerun")
    assert res["ok"] == "rerun" and bot_comment(world) and world["gate"]
    assert (555, "eyes") in world["reactions"] and (555, "rocket") in world["reactions"]
    # seen live: the proposal is edited in place far up the thread, so the bot must answer next
    # to the command or a successful rerun looks like it did nothing
    reply = world["comments"][-1]["body"]
    assert reply.startswith("@bob re-review done") and f"#issuecomment-{res['comment_id']}" in reply
    assert "gate **failure**" in reply and "/100" in reply


async def test_rerun_skip_and_failure_are_reported_not_silent(world, monkeypatch):
    world["pr"]["state"] = "closed"                       # ingest skips closed PRs
    res = await cmd(world, "bob", "/ai-review rerun")
    assert res["skipped"] and (555, "rocket") not in world.get("reactions", [])
    assert world["comments"][-1]["body"] == "@bob re-review skipped: PR is closed."

    import latest_ai_development.__main__ as M

    async def broken(*a, **k):
        return {"skip": "ingest failed: GitHubError: 503", "error": True}
    monkeypatch.setattr(M, "run_review", broken)
    res = await cmd(world, "bob", "/ai-review rerun", comment_id=556)
    assert "503" in res["error"] and (556, "rocket") not in world.get("reactions", [])
    assert world["comments"][-1]["body"].startswith("@bob re-review did not finish: ingest failed")


# ---------- explain (1 LLM call) ----------
async def test_explain_uses_one_call_and_redacts(world):
    await posted(world)
    st = hidden.decode(bot_comment(world)["body"])
    sql = next(f for f in st["findings"] if "SQL" in f["title"])
    log: list = []

    def script(role, req, model):
        assert "pr_data" in json.dumps(req.contents[0].model_dump(mode="json"))
        assert AWS_KEY not in json.dumps(req.contents[0].model_dump(mode="json"))   # model never sees it
        return f"The query interpolates user_id. Also the key {AWS_KEY} leaks."

    pool = ModelPool.from_env({"GROQ_KEY_1": "q"}, providers={"groq": ProviderSpec(("groq/a",), 600, 5, 100)},
                              inner_factory=factory(script, log))
    world["contents"][(HEAD, "app/db.py")] = world["contents"][(HEAD, "app/db.py")]
    res = await cmd(world, "alice", f"/ai-review explain {sql['id']}", pool=pool)
    assert res["ok"] == "explain" and len(log) == 1
    reply = world["comments"][-1]["body"]
    assert "interpolates user_id" in reply and AWS_KEY not in reply
