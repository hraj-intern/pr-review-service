"""Stage 0+1: gate + ingest. Everything that can end the run cheaply happens here, first."""

from __future__ import annotations

import os
import posixpath
import re
from typing import Any

from google.adk.agents.invocation_context import InvocationContext

from ..analyzers import diff as D
from ..analyzers.filters import is_test_file, language, matches
from ..analyzers.linters import BIOME_CONFIG_FILES, ESLINT_CONFIG_FILES, JS_LANGS
from ..config import REPO_CONFIG_PATH, ReviewConfig
from ..github.mcp_client import GitHubError
from ..github.pr_ref import PRRefError, parse_pr_ref
from ..github.reader import GitHubReader
from ..hitl.state import find_bot_state
from ..schemas import FileChange, PRRef
from .base import TRACE_ORDER, Stage, deps

LINTABLE_OR_DUP = {"python", "javascript", "typescript", "java", "go", "ruby", "php", "csharp", "kotlin"}
MAX_SIBLINGS = 20
CONVENTION_FILES = (".github/CONTRIBUTING.md", "CONTRIBUTING.md", "docs/CONTRIBUTING.md", "STYLEGUIDE.md")
_FORCE = re.compile(r"(?i)\b(force|rerun)\b")
_MODE = re.compile(r"(?i)\bmode\s*[=:]\s*(propose|auto)\b")
# Chat is draft mode (report only) unless the user explicitly asks to post. Deliberately explicit
# phrases: a PR URL or casual text ("review this post") must never write to GitHub.
_POST = re.compile(r"(?i)\b(post it|post to github|post (the )?(review|results|comments?)|publish to github)\b"
                   r"|(?:^|\s)--post\b")
_AUTO = re.compile(r"(?i)\b(automated|auto)[ -]?(review )?mode\b|\bmode\s*[=:]\s*auto\b")


def default_repo(ctx: InvocationContext) -> str | None:
    """Repo used for a bare PR id ("12", "#12"): explicit config, CI repo, else the repo of the
    last PR reviewed in this chat session."""
    return (os.environ.get("AI_REVIEW_DEFAULT_REPO") or os.environ.get("GITHUB_REPOSITORY")
            or ctx.session.state.get("last_repo"))


def _request(ctx: InvocationContext) -> dict[str, Any]:
    """The PR to review comes from the user's message (chat: `adk web`/`adk run`) or from the CLI,
    which pre-seeds state with extra options (post/mode/force) for the same PR."""
    parts = (ctx.user_content.parts or []) if ctx.user_content else []
    text = " ".join(p.text or "" for p in parts)
    ref: PRRef = parse_pr_ref(text, default_repo(ctx))
    seeded = ctx.session.state.get("request") or {}
    if seeded.get("origin") == "cli" and (seeded["owner"], seeded["repo"], seeded["number"]) == \
            (ref.owner, ref.repo, ref.number):
        return seeded
    auto = bool(_AUTO.search(text))
    post = auto or bool(_POST.search(text))
    mode = "auto" if auto else (m[1].lower() if (m := _MODE.search(text)) else None)
    # an explicit "post it" in chat is a deliberate request: don't skip as "already reviewed"
    return {**ref.model_dump(), "origin": "chat", "post": post, "mode": mode,
            "force": post or bool(_FORCE.search(text))}


# Every key a run produces. Reset at the start of each run so a second PR in the same chat
# session never inherits the previous run's skip flag, findings or LLM output.
RUN_KEYS = ("skip", "error", "pr", "config", "prior", "files", "contents", "context_contents",
            "conventions", "lint_configs", "lint_notes", "components", "commits", "review_threads", "ci",
            "coverage", "code_findings",
            "llm_findings", "triage", "summary", "reviewers", "findings", "suppressed_count", "result",
            "llm_usage", "proposal_md", "posted", "raw_triage", "raw_correctness", "raw_security",
            "raw_maintainability", "raw_test_gap", "raw_verify") + tuple(f"trace_{n}" for n in TRACE_ORDER)
USAGE = ("Give me a GitHub pull request to review, e.g. `https://github.com/owner/repo/pull/12`, "
         "`owner/repo#12`, or just `#12` once a repository is known.")


def is_bot(pr: dict) -> bool:
    return pr.get("author_type") == "Bot" or str(pr.get("author", "")).endswith("[bot]")


class IngestStage(Stage):
    skippable: bool = False

    async def process(self, ctx: InvocationContext):
        reset = dict.fromkeys(RUN_KEYS)
        try:
            req = _request(ctx)
        except PRRefError as exc:
            hint = "" if default_repo(ctx) else " (no default repository known for a bare PR number)"
            return {**reset, "skip": f"no PR reference{hint}"}, f"{USAGE}\n\n{exc}"
        ref = PRRef(owner=req["owner"], repo=req["repo"], number=req["number"])
        async with deps.github_factory(write=False) as gh:
            r = GitHubReader(gh, ref.owner, ref.repo)
            pr = await r.pull_request(ref.number)
            delta: dict[str, Any] = {**reset, "request": req, "pr": pr, "last_repo": f"{ref.owner}/{ref.repo}"}

            # repo config comes from the BASE branch so a PR cannot weaken its own review
            cfg = ReviewConfig.from_yaml(await r.file_text(REPO_CONFIG_PATH, pr["base_sha"]))
            if req.get("mode"):
                cfg.mode = req["mode"]
            delta["config"] = cfg.model_dump()

            if reason := self._gate_pr(pr, cfg):
                return {**delta, "skip": reason}, f"Skipped {ref.slug}: {reason}"

            comments = await r.issue_comments(ref.number)
            comment_id, prior = find_bot_state(comments)
            delta["prior"] = {"comment_id": comment_id, "state": prior}
            # dedupe only matters for runs that post (CI): a person asking in chat always gets a review
            if prior and prior.get("head_sha") == pr["head_sha"] and not req.get("force") and req.get("post"):
                return {**delta, "skip": "head commit already reviewed (use rerun to force)"}, \
                    f"Skipped {ref.slug}: already reviewed {pr['head_sha'][:7]}"

            raw = await r.files(ref.number, cfg.limits.max_files)
            files, budget = [], cfg.limits.max_patch_lines
            for f in raw:
                fc = FileChange(path=f["path"], status=f["status"], additions=f["additions"],
                                deletions=f["deletions"], language=language(f["path"]))
                fc.hunks = D.parse_patch(f["patch"])
                fc.added_lines = D.added_lines(fc.hunks)
                if matches(fc.path, cfg.all_ignore_globs):
                    fc.ignored_reason = "ignored by glob"
                elif not f["patch"] and fc.status != "removed":
                    fc.ignored_reason = "binary or too large for a patch"
                elif fc.hunks and D.is_whitespace_only(fc.hunks):
                    fc.ignored_reason = "whitespace-only"
                elif budget <= 0:
                    fc.ignored_reason = "not reviewed (size budget)"
                budget -= 0 if fc.ignored_reason else fc.additions + fc.deletions
                if fc.ignored_reason:
                    fc.hunks = []  # don't carry patches for files we won't review
                files.append(fc)

            active = [f for f in files if not f.ignored_reason]
            delta["files"] = [f.model_dump() for f in files]
            if not active:
                return {**delta, "skip": "only ignored/generated/whitespace changes"}, \
                    f"Skipped {ref.slug}: nothing reviewable"
            if all(matches(f.path, cfg.doc_globs) for f in active):
                return {**delta, "skip": "documentation-only change"}, f"Skipped {ref.slug}: docs only"

            # head contents for linters + duplication (bounded by count and size)
            contents: dict[str, str] = {}
            for fc in active:
                if fc.status == "removed" or fc.language not in LINTABLE_OR_DUP:
                    continue
                text = await r.file_text(fc.path, pr["head_sha"])
                if text is not None and len(text.encode()) <= cfg.limits.max_file_bytes:
                    contents[fc.path] = text
            delta["contents"] = contents
            delta["context_contents"] = await self._sibling_contents(r, active, pr["head_sha"], cfg)
            delta["conventions"] = await self._conventions(r, pr["base_sha"])
            delta["lint_configs"] = await self._lint_configs(r, active, pr["base_sha"])
            delta["commits"], delta["review_threads"] = await self._history(r, ref.number)
            # our own inline comments carry a fingerprint: treat them as published even if the
            # hidden state was lost or edited, so publishing again can never duplicate them
            if prior is not None and delta["review_threads"]:
                for fp in {t["fp"] for t in delta["review_threads"] if t.get("fp")}:
                    prior.setdefault("published", {}).setdefault(fp, {"by": "existing comment"})

        n_tests = sum(is_test_file(f.path) for f in active)
        return delta, (f"Ingested {ref.slug} @ {pr['head_sha'][:7]}: {len(active)} file(s) to review "
                       f"({n_tests} test), {len(files) - len(active)} skipped.")

    @staticmethod
    async def _sibling_contents(r: GitHubReader, active: list[FileChange], ref: str,
                                cfg: ReviewConfig) -> dict[str, str]:
        """Untouched same-directory, same-language files: the usual source of copy-paste.
        Bounded so duplication context never dominates MCP calls."""
        touched = {f.path for f in active}
        langs = {f.language for f in active if f.language in LINTABLE_OR_DUP and not is_test_file(f.path)}
        dirs = sorted({posixpath.dirname(f.path) for f in active
                       if f.language in langs and not is_test_file(f.path)})
        out: dict[str, str] = {}
        for d in dirs[:5]:
            for e in await r.list_dir(d, ref):
                if len(out) >= MAX_SIBLINGS:
                    return out
                p = e["path"]
                if (e["type"] != "file" or p in touched or language(p) not in langs or is_test_file(p)
                        or e["size"] > cfg.limits.max_file_bytes or matches(p, cfg.all_ignore_globs)):
                    continue
                if (text := await r.file_text(p, ref)) is not None:
                    out[p] = text
        return out

    @staticmethod
    async def _history(r: GitHubReader, number: int) -> tuple[list[dict], list[dict]]:
        """Commits + existing inline review threads. Optional context: never fails the review."""
        out: list[list[dict]] = []
        for fn in (r.commits, r.review_threads):
            try:
                out.append(await fn(number))
            except GitHubError:
                out.append([])
        return out[0], out[1]

    @staticmethod
    async def _lint_configs(r: GitHubReader, active: list[FileChange], base_sha: str) -> dict[str, str]:
        """Repo-root linter configs from the BASE branch (only fetched when JS/TS changed)."""
        if not any(f.language in JS_LANGS for f in active):
            return {}
        root = {e["path"] for e in await r.list_dir("", base_sha) if e["type"] == "file"}
        out = {}
        for name in BIOME_CONFIG_FILES + ESLINT_CONFIG_FILES:
            if name in root and (text := await r.file_text(name, base_sha)) is not None:
                out[name] = text[:50_000]
                if name in BIOME_CONFIG_FILES:
                    break
        return out

    @staticmethod
    async def _conventions(r: GitHubReader, base_sha: str) -> str:
        """Repo conventions from the BASE branch (a PR can't rewrite its own rules)."""
        for path in CONVENTION_FILES:
            if text := await r.file_text(path, base_sha):
                return f"[{path}]\n{text[:4000]}"
        return ""

    @staticmethod
    def _gate_pr(pr: dict, cfg: ReviewConfig) -> str | None:
        if pr.get("state") and pr["state"] != "open":
            return f"PR is {pr['state']}"
        if pr.get("draft"):
            return "draft PR"
        if cfg.skip_bots and is_bot(pr):
            return f"bot author ({pr.get('author')})"
        if cfg.gate.skip_label in pr.get("labels", []):
            return f"label '{cfg.gate.skip_label}'"
        return None
