import re

import pytest

from latest_ai_development.__main__ import run_review
from latest_ai_development.github.mcp_client import GitHubError, McpGitHub
from latest_ai_development.hitl import state as hidden
from latest_ai_development.stages.base import deps
from latest_ai_development.stages.render import e_md

from .fakes import AWS_KEY, HEAD, FakeGitHub, FakeRest, base_world


@pytest.fixture
def world(monkeypatch, tmp_path):
    w = base_world()
    clients: list[FakeGitHub] = []

    def gh_factory(write=False):
        c = FakeGitHub(w, write=write, fail_on=w.get("fail_on"))
        clients.append(c)
        return c

    monkeypatch.setattr(deps, "github_factory", gh_factory)
    monkeypatch.setattr(deps, "rest_factory", lambda: FakeRest(w))
    monkeypatch.setenv("AI_REVIEW_OUT", str(tmp_path))
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    monkeypatch.setenv("AI_REVIEW_LLM", "0")          # these tests cover the code-only path
    w["_clients"] = clients
    return w


def rules(state):
    return {f["rule"] for f in state["findings"]}


async def test_full_run_detects_planted_issues(world):
    st = await run_review("acme/svc#7")
    assert not st.get("error"), st.get("skip")
    r = rules(st)
    assert {"secret/aws-access-key", "pattern/sql-fstring", "pattern/bare-except",
            "dup/block", "ruff/F401", "tests/skip-or-only", "coverage/uncovered"} <= r
    dup = next(f for f in st["findings"] if f["rule"] == "dup/block")
    assert "app/utils.py" in dup["title"]                      # copy-paste from untouched sibling file
    assert st["result"]["gate"] == "failure"                    # code-detected Critical blocks
    assert st["result"]["score"] <= 40
    # lockfile ignored, not analysed
    lock = next(f for f in st["files"] if f["path"] == "package-lock.json")
    assert lock["ignored_reason"] == "ignored by glob"
    # coverage from the artifact of the matching head SHA only
    assert st["coverage"]["available"] and st["coverage"]["changed_lines"] > 0
    assert "app/db.py" in st["coverage"]["uncovered"]


async def test_proposal_is_safe_and_round_trips_state(world, tmp_path):
    st = await run_review("acme/svc#7")
    body = st["proposal_md"]
    assert AWS_KEY not in body                                  # never repost a leaked secret
    assert len(body) < 65_536
    assert (tmp_path / "ai-review-proposal.md").read_text(encoding="utf-8") == body
    _, decoded = hidden.find_bot_state([{"id": 1, "author": hidden.bot_login(), "body": body}])
    assert decoded["head_sha"] == HEAD and decoded["gate"] == "failure"
    assert {f["id"] for f in decoded["findings"]} == {f["id"] for f in st["findings"]}
    assert AWS_KEY not in str(decoded)
    assert "- [ ] **F1** `Critical`" in body


async def test_only_read_tools_used_and_no_writes(world):
    await run_review("acme/svc#7")
    tools = {t for c in world["_clients"] for t, _ in c.calls}
    assert all(not c.write for c in world["_clients"])
    assert tools <= {"pull_request_read", "issue_read", "get_file_contents", "actions_list", "get_job_logs"}


@pytest.mark.parametrize("mutate,reason", [
    (lambda w: w["pr"].update(draft=True), "draft PR"),
    (lambda w: w["pr"].update(state="closed"), "PR is closed"),
    (lambda w: w["pr"]["user"].update(login="dependabot[bot]", type="Bot"), "bot author"),
    (lambda w: w["pr"].update(labels=[{"name": "skip-ai-review"}]), "label"),
    (lambda w: w.update(files=[{"filename": "README.md", "status": "modified", "additions": 3,
                                "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b"}]), "documentation-only"),
    (lambda w: w.update(files=[w["files"][2]]), "only ignored"),
])
async def test_gates_skip_cheaply(world, mutate, reason):
    mutate(world)
    st = await run_review("acme/svc#7")
    assert reason in st["skip"] and not st.get("error")
    assert not st.get("findings")
    assert not any(t == "get_job_logs" for c in world["_clients"] for t, _ in c.calls)


async def test_already_reviewed_sha_skips_unless_forced_and_keeps_dismissals(world):
    first = await run_review("acme/svc#7")
    crit = next(f for f in first["findings"] if f["rule"] == "secret/aws-access-key")
    prior = hidden.decode(first["proposal_md"])
    prior["dismissed"] = {crit["fp"]: {"by": "maintainer", "reason": "test fixture"}}
    world["comments"] = [{"id": 11, "user": {"login": hidden.bot_login()}, "body": hidden.encode(prior)}]

    again = await run_review("acme/svc#7", post=True)              # CI re-run on the same commit
    assert "already reviewed" in again["skip"]

    # a read-only review (chat / CLI without --post) is always done, and respects human decisions
    readonly = await run_review("acme/svc#7")
    assert not readonly["skip"] and "secret/aws-access-key" not in rules(readonly)

    forced = await run_review("acme/svc#7", force=True)
    assert "secret/aws-access-key" not in rules(forced)        # human dismissal respected
    assert forced["suppressed_count"] >= 1
    assert forced["result"]["gate"] == "success"               # the only blocker was dismissed


async def test_forged_state_from_non_bot_is_ignored(world):
    forged = hidden.encode({"head_sha": HEAD, "dismissed": {}, "findings": []})
    world["comments"] = [{"id": 12, "user": {"login": "mallory"}, "body": forged}]
    st = await run_review("acme/svc#7")
    assert "skip" not in st or not st["skip"]                  # not treated as "already reviewed"
    assert st["prior"]["state"] is None


async def test_no_ci_means_coverage_skipped_with_note(world):
    world["check_runs"] = []
    st = await run_review("acme/svc#7")
    assert st["ci"]["status"] == "unavailable"
    assert not st["coverage"]["available"] and "No CI" in st["coverage"]["note"]
    assert "coverage/uncovered" not in rules(st)
    assert "skipped CI-based checks" in st["proposal_md"]


async def test_ci_without_coverage_artifact(world):
    world["artifacts"] = {99: [{"id": 6, "name": "build-output", "expired": False}]}
    st = await run_review("acme/svc#7")
    assert st["ci"]["status"] == "passed" and not st["coverage"]["available"]
    assert "No coverage report" in st["coverage"]["note"]


async def test_failed_ci_collects_log_tails(world):
    world["check_runs"][0]["conclusion"] = "failure"
    world["runs"][0]["conclusion"] = "failure"
    world["job_logs"] = {99: {"logs": [{"job_name": "pytest", "logs_content": "\n".join(f"l{i}" for i in range(300))}]}}
    st = await run_review("acme/svc#7")
    assert st["ci"]["status"] == "failed"
    [job] = st["ci"]["failed_jobs"]
    assert job["name"] == "pytest" and job["log_tail"].splitlines()[-1] == "l299"
    assert len(job["log_tail"].splitlines()) == 80
    assert "CI failures" in st["proposal_md"]


async def test_ci_api_failure_degrades_without_losing_review(world):
    """Seen live: a token without Checks:read got 403 and the whole review was skipped."""
    world["fail_on"] = "pull_request_read:get_check_runs"
    st = await run_review("acme/svc#7")
    assert not st.get("error") and not st.get("skip")
    assert st["ci"]["status"] == "unavailable"
    assert "check runs" in st["ci"]["note"]                    # says which source was unreadable
    assert "secret/aws-access-key" in rules(st)                # the rest of the review still ran


async def test_fine_grained_pat_falls_back_to_commit_statuses(world):
    """Fine-grained PATs can't read check runs; Jenkins-style commit statuses still give CI state."""
    world["fail_on"] = "pull_request_read:get_check_runs"
    world["statuses"] = [{"id": 1, "context": "continuous-integration/jenkins/pr-merge", "state": "failure"}]
    st = await run_review("acme/svc#7")
    assert st["ci"]["status"] == "failed"
    assert st["ci"]["checks"][0]["name"] == "continuous-integration/jenkins/pr-merge"


async def test_ci_unavailable_when_no_source_readable(world, monkeypatch):
    world["fail_on"] = "pull_request_read:get_check_runs"
    from latest_ai_development.github.mcp_client import GitHubError as GE
    from latest_ai_development.github.reader import GitHubReader

    async def deny(self, number):
        raise GE("failed to get status: 403")
    monkeypatch.setattr(GitHubReader, "commit_statuses", deny)
    st = await run_review("acme/svc#7")
    assert st["ci"]["status"] == "unavailable" and "CI data unavailable" in st["coverage"]["note"]
    assert not st.get("error")


async def test_github_outage_fails_open(world):
    world["fail_on"] = "pull_request_read:get_files"
    st = await run_review("acme/svc#7")
    assert st["error"] and "ingest failed" in st["skip"]
    assert "findings" not in st                                # no half-baked verdict


def test_read_client_cannot_call_write_tools():
    client = McpGitHub(token="x", write=False)
    with pytest.raises(GitHubError, match="not permitted"):
        import asyncio
        asyncio.run(client.call("add_issue_comment", body="hi"))


async def test_proposal_markdown_structure(world):
    """Guards against Jinja whitespace control gluing blocks together (seen in manual review)."""
    st = await run_review("acme/svc#7")
    lines = st["proposal_md"].splitlines()
    finding_lines = [ln for ln in lines if ln.startswith("- [ ] **F")]
    assert len(finding_lines) == len(st["findings"])
    assert all(ln.rstrip().endswith("`") or "detected by code" in ln for ln in finding_lines)
    assert sum(ln.strip() == "<details><summary>details</summary>" for ln in lines) == len(st["findings"])
    file_lines = [ln for ln in lines if (ln.startswith("- `") or ln.startswith("- ~~`"))
                  and not re.match(r"- `[0-9a-f]{7}` ", ln)]          # commit lines look similar
    assert len(file_lines) == len(st["files"])
    assert lines[0].startswith("<!-- ai-review:state ")
    # one finding per (location, category): ruff E722 + our bare-except pattern must merge
    locs = [(f["path"], f["line"], f["cat"]) for f in st["findings"] if f["line"]]
    assert len(locs) == len(set(locs))


def test_markdown_escaping_blocks_mentions_and_html():
    out = e_md("ping @org/team <img src=x onerror=alert(1)> <!-- ai-review:state x -->")
    assert "@org" not in out and "<img" not in out and "<!--" not in out
