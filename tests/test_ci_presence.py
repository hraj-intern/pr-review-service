"""CI presence detection: wait/use CI only when the repo has CI that reports to GitHub."""

import pytest

from latest_ai_development.__main__ import run_review
from latest_ai_development.analyzers.ci import describe_ci, detect_ci
from latest_ai_development.stages import ci_stage

from .fakes import BASE
from .test_pipeline import world  # noqa: F401 — fixture

CI_YML = "name: CI\non:\n  pull_request:\n  push:\n    branches: [main]\njobs: {}\n"
OUR_YML = "on: pull_request_target\njobs:\n  review:\n    steps:\n      - uses: hraj-intern/pr-review-agent@v0.1.3\n"
CMD_YML = "on: issue_comment\njobs:\n  c:\n    steps:\n      - uses: hraj-intern/pr-review-agent@v0.1.3\n"
RELEASE_YML = "on:\n  release:\n    types: [published]\njobs: {}\n"


def test_detect_ignores_our_own_and_non_pr_workflows():
    found = detect_ci({".github/workflows/ai-review.yml": OUR_YML,
                       ".github/workflows/ai-review-command.yml": CMD_YML,
                       ".github/workflows/release.yml": RELEASE_YML}, ["README.md"])
    assert found == {"actions": [], "external": []} and describe_ci(found) == ""


def test_detect_actions_and_external():
    found = detect_ci({".github/workflows/ci.yml": CI_YML}, ["Jenkinsfile.ci", ".gitlab-ci.yml", "src"])
    assert found == {"actions": ["ci"], "external": ["GitLab CI", "Jenkins"]}
    assert describe_ci(found) == "GitHub Actions: ci; GitLab CI; Jenkins"


def test_pull_request_target_alone_is_not_ci():
    assert detect_ci({"w.yml": "on: pull_request_target\njobs: {}\n"}, []) == {"actions": [], "external": []}


def test_service_action_is_ours_but_template_package_is_not():
    ours = "on: pull_request\njobs:\n  r:\n    steps:\n      - uses: hraj-intern/pr-review-service@v0.2.0\n"
    template_ci = "on: pull_request\njobs:\n  t:\n    steps:\n      - run: uv run pytest src/latest_ai_development\n"
    assert detect_ci({"a.yml": ours, "ci.yml": template_ci}, [])["actions"] == ["ci"]


@pytest.fixture
def in_actions(monkeypatch):
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    sleeps = []

    async def fake_sleep(s):
        sleeps.append(s)
        if hook := sleeps_hook.get("fn"):
            hook(len(sleeps))
    sleeps_hook: dict = {}
    monkeypatch.setattr(ci_stage.asyncio, "sleep", fake_sleep)
    return sleeps, sleeps_hook


async def test_repo_without_ci_skips_immediately_with_note(world, in_actions):  # noqa: F811
    sleeps, _ = in_actions
    world["check_runs"] = []
    world["contents"][(BASE, ".github/workflows/ai-review.yml")] = OUR_YML
    st = await run_review("acme/svc#7")
    assert sleeps == []                                    # nothing to wait for
    assert st["ci"]["status"] == "unavailable" and st["ci"]["configured"] == ""
    assert st["coverage"]["note"].startswith("No CI configured for this repository; skipped CI-based checks")
    assert "CI not configured" in st["proposal_md"] and "No CI configured for this repository" in st["proposal_md"]
    assert st["findings"]                                  # agent flow still reviewed the code


async def test_external_ci_that_does_not_report_is_named(world, in_actions):  # noqa: F811
    sleeps, _ = in_actions
    world["check_runs"] = []
    world["contents"][(BASE, "Jenkinsfile.ci")] = "pipeline {}"
    st = await run_review("acme/svc#7")
    assert sleeps == []
    assert st["ci"]["configured"] == "Jenkins"
    assert "Jenkins found, but it does not report results to GitHub" in st["coverage"]["note"]


async def test_external_ci_that_reports_is_waited_for(world, in_actions):  # noqa: F811
    sleeps, hook = in_actions
    world["check_runs"] = []
    world["contents"][(BASE, "Jenkinsfile")] = "pipeline {}"
    world["base_status_contexts"] = ["continuous-integration/jenkins/pr-merge"]
    hook["fn"] = lambda n: world.update(statuses=[{"id": 1, "context": "jenkins", "state": "success"}])
    st = await run_review("acme/svc#7")
    assert len(sleeps) == 1 and st["ci"]["status"] == "passed" and st["ci"]["configured"] == "Jenkins"


async def test_actions_ci_registering_late_is_waited_for_and_used(world, in_actions):  # noqa: F811
    sleeps, hook = in_actions
    checks = world["check_runs"]
    world["check_runs"] = []                               # our job started before CI registered
    world["contents"][(BASE, ".github/workflows/ci.yml")] = CI_YML

    def register(n):
        if n == 2:
            world["check_runs"] = checks
    hook["fn"] = register
    st = await run_review("acme/svc#7")
    assert len(sleeps) == 2
    assert st["ci"]["status"] == "passed" and st["ci"]["configured"] == "GitHub Actions: ci"
    assert st["coverage"]["available"]                     # CI artifacts used
    assert "CI passed (GitHub Actions: ci)" in st["proposal_md"]


async def test_checks_without_known_config_still_count(world):  # noqa: F811
    st = await run_review("acme/svc#7")                     # base world: checks, no config files
    assert st["ci"]["status"] == "passed" and st["ci"]["configured"] == "CI via GitHub checks"
