"""Stage 2: CI status, coverage artifact, failed-job log tails.

Never runs tests. If CI has no coverage (or no CI at all) the section is skipped with a note.
Waiting is bounded and only happens in GitHub Actions (locally we take what exists now).
"""

from __future__ import annotations

import asyncio
import re
import time

from google.adk.agents.invocation_context import InvocationContext

from ..analyzers import ci as CI
from ..analyzers import coverage as COV
from ..analyzers.filters import is_test_file
from ..config import ReviewConfig
from ..github.mcp_client import GitHubError
from ..github.reader import GitHubReader
from ..schemas import CIInfo, CoverageResult, FileChange
from .base import Stage, deps, in_ci

COVERAGE_ARTIFACT = re.compile(r"(?i)cov|lcov|test[-_ ]?(results|report)")
MAX_ARTIFACTS = 3


class CIStage(Stage):
    async def process(self, ctx: InvocationContext):
        # CI data is optional context: a missing permission or API error must not cost the review
        try:
            return await self._collect(ctx)
        except GitHubError as exc:
            reason = str(exc).split(":")[0][:120]
            note = f"CI data unavailable ({reason}); coverage check skipped."
            info = CIInfo(status="unavailable", note=note)
            return {"ci": info.model_dump(), "coverage": CoverageResult(note=note).model_dump()}, \
                f"CI: unavailable ({reason})"

    async def _collect(self, ctx: InvocationContext):
        st = ctx.session.state
        cfg = ReviewConfig.model_validate(st["config"])
        pr, req = st["pr"], st["request"]
        files = [FileChange.model_validate(f) for f in st["files"]]

        async with deps.github_factory(write=False) as gh:
            r = GitHubReader(gh, req["owner"], req["repo"])
            presence = await self._detect(r, req, pr)
            info = await self._wait_for_checks(r, req["number"], cfg, expect=presence["expected"])
            # checks with no config file we recognise = a GitHub App CI; still real CI
            info.configured = presence["label"] or ("CI via GitHub checks" if info.checks else "")
            coverage = CoverageResult(note="No coverage report found in CI artifacts; coverage check skipped.")
            if info.status in ("passed", "failed"):
                runs = await r.workflow_runs_for_sha(pr["head_ref"], pr["head_sha"])
                coverage = await self._coverage(r, req, runs, files) or coverage
                if info.status == "failed":
                    for run in [x for x in runs if x.get("conclusion") in CI.FAILED][:2]:
                        for job in await r.failed_job_logs(run["id"], cfg.limits.ci_log_tail_lines):
                            info.failed_jobs.append({"run": run["name"], "name": job["name"],
                                                     "log_tail": _tail(job["log_tail"], cfg.limits.ci_log_tail_lines)})
            elif info.status == "pending":
                coverage.note = "CI did not finish within the wait window; coverage check skipped."
            else:
                coverage.note = presence["skip_note"]

        msg = f"CI: {info.status}" + (f" [{info.configured}]" if info.configured else " [none configured]") \
            + (f", diff coverage {coverage.percent}%" if coverage.percent is not None else "")
        return {"ci": info.model_dump(), "coverage": coverage.model_dump()}, msg

    async def _detect(self, r: GitHubReader, req: dict, pr: dict) -> dict:
        """Does the repo have CI that reports to GitHub? Read from the base branch so a PR can't
        fake it. Decides whether waiting makes sense and what to tell the reader if we skip."""
        base = pr["base_sha"]
        workflows = {}
        for e in (await r.list_dir(".github/workflows", base))[:15]:
            if e["type"] == "file" and e["path"].endswith((".yml", ".yaml")):
                workflows[e["path"]] = await r.file_text(e["path"], base) or ""
        root = [e["path"].rsplit("/", 1)[-1] for e in await r.list_dir("", base)]
        found = CI.detect_ci(workflows, root)
        reports = bool(found["actions"])
        if found["external"] and not reports:
            rest = deps.rest_factory()
            try:   # external CI only helps if it posts statuses; the base commit tells us if it does
                reports = any(c and not CI.SELF_CHECK_NAMES.search(c)
                              for c in await rest.status_contexts(req["owner"], req["repo"], base))
            except Exception:  # noqa: BLE001 — detection is best effort; fall back to "not reporting"
                reports = False
            finally:
                await rest.aclose()
        label = CI.describe_ci(found)
        skipped = ("skipped CI-based checks (test results, coverage); "
                   "this review uses code analysis and the AI agents only.")
        if not label:
            note = f"No CI configured for this repository; {skipped}"
        elif not reports:
            note = f"{label} found, but it does not report results to GitHub; {skipped}"
        else:
            note = f"{label} is configured but reported no checks for this commit; {skipped}"
        return {"expected": reports, "label": label, "skip_note": note}

    async def _wait_for_checks(self, r: GitHubReader, number: int, cfg: ReviewConfig, *,
                               expect: bool) -> CIInfo:
        """Waits only when the repo has CI that reports to GitHub. Then "no checks yet" counts as
        pending too: in Actions our job often starts before the repo's CI has registered its checks.
        Checks that already exist prove CI reports here, so those are waited on regardless."""
        deadline = time.monotonic() + (cfg.limits.ci_wait_seconds if in_ci() else 0)
        while True:
            signals, missing = await r.ci_signals(number)
            info = CI.summarise_checks(signals)
            if missing:
                info.note = (info.note + " " if info.note else "") + f"(not readable with this token: {missing})"
            waiting = info.status == "pending" or (expect and info.status == "unavailable")
            if not waiting or time.monotonic() >= deadline:
                return info
            await asyncio.sleep(cfg.limits.ci_poll_seconds)

    async def _coverage(self, r: GitHubReader, req: dict, runs: list[dict],
                        files: list[FileChange]) -> CoverageResult | None:
        changed = {f.path: f.added_lines for f in files
                   if not f.ignored_reason and not is_test_file(f.path) and f.added_lines}
        if not changed:
            return CoverageResult(note="No changed source lines to check coverage for.")
        reports: dict[str, COV.LineHits] = {}
        rest = deps.rest_factory()
        try:
            checked = 0
            for run in runs:
                for art in await r.artifacts(run["id"]):
                    if art["expired"] or not COVERAGE_ARTIFACT.search(art["name"]) or checked >= MAX_ARTIFACTS:
                        continue
                    checked += 1
                    members = await rest.artifact_files(req["owner"], req["repo"], art["id"],
                                                        COV.is_coverage_file)
                    for name, data in members.items():
                        try:
                            if hits := COV.parse_any(name, data):
                                reports[f"{art['name']}/{name}"] = hits
                        except Exception:  # noqa: BLE001 — a malformed report must not kill the run
                            continue
        finally:
            await rest.aclose()
        return COV.diff_coverage(reports, changed) if reports else None


def _tail(text: str, n: int) -> str:
    return "\n".join((text or "").splitlines()[-n:])
