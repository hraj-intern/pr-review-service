"""Builds the minimal input each LLM role sees. Token control lives here:
compact diffs (changed lines +/- N context), only triaged files, hard character budgets,
scanner signals instead of raw files."""

from __future__ import annotations

from ..analyzers import diff as D
from ..analyzers.filters import is_test_file
from ..schemas import FileChange

ROLE_CHAR_BUDGET = {"triage": 9_000, "correctness": 24_000, "security": 20_000,
                    "maintainability": 20_000, "test_gap": 10_000, "verify": 12_000}
CHARS_PER_TOKEN = 4  # rough, used only for budgeting


def _wrap(body: str) -> str:
    # neutralise attempts to close the data block from inside PR content
    return "<pr_data>\n" + body.replace("</pr_data>", "</pr_data_>") + "\n</pr_data>"


def active_files(st: dict) -> list[FileChange]:
    return [FileChange.model_validate(f) for f in st["files"] if not f.get("ignored_reason")]


def pack_diffs(files: list[FileChange], budget: int, context: int) -> tuple[str, list[str]]:
    """Highest-risk first; files that don't fit are listed as skipped (never silently dropped)."""
    order = sorted(files, key=lambda f: (-len(f.risk_tags), is_test_file(f.path), -(f.additions + f.deletions)))
    parts, used, skipped = [], 0, []
    for f in order:
        block = D.compact(f.path, f.hunks, context)
        if used + len(block) > budget:
            if used == 0:                      # always include something from the top file
                block = block[:budget]
            else:
                skipped.append(f.path)
                continue
        parts.append(block)
        used += len(block)
    return "\n\n".join(parts), skipped


def pr_header(st: dict) -> str:
    pr = st["pr"]
    body = (pr.get("body") or "").strip()
    return f"PR title: {pr.get('title', '')}\nPR description: {body[:1200]}"


def commits_block(st: dict, limit: int = 15) -> str:
    rows = [f"- {c['message']}" for c in (st.get("commits") or [])[:limit] if c.get("message")]
    return "Commits:\n" + "\n".join(rows) if rows else ""


def human_threads(st: dict, paths: set[str] | None = None) -> list[dict]:
    """Open, current inline threads started by people (not the bot's own published comments)."""
    return [t for t in (st.get("review_threads") or [])
            if not t.get("fp") and not t.get("resolved") and not t.get("outdated")
            and (paths is None or t.get("path") in paths)]


def threads_block(st: dict, paths: set[str]) -> str:
    rows = [f"- {t['path']}:{t.get('line') or '-'} @{t.get('author')}: {' '.join(t['body'].split())[:200]}"
            for t in human_threads(st, paths)[:15]]
    return ("Already raised by human reviewers (do NOT repeat these; only add new issues):\n" + "\n".join(rows)
            if rows else "")


def components_block(st: dict) -> str:
    c = st.get("components") or {}
    rows = [f"- API {a['method']} {a['path']} ({a['file']})" for a in c.get("apis", [])[:10]]
    rows += [f"- dependency {d['name']} {d['version']}" for d in c.get("dependencies", [])[:10]]
    rows += [f"- {i['kind']}: {i['file']}" for i in c.get("infra", [])[:10]]
    rows += [f"- external package used: {p}" for p in c.get("new_imports", [])[:10]]
    return "Detected components:\n" + "\n".join(rows) if rows else ""


def triage_input(st: dict) -> str:
    files = active_files(st)
    listing = "\n".join(f"- {f.path} (+{f.additions}/-{f.deletions}) {','.join(f.risk_tags)}" for f in files)
    diffs, skipped = pack_diffs(files, ROLE_CHAR_BUDGET["triage"], context=1)
    note = f"\n(diff truncated; not shown: {', '.join(skipped)})" if skipped else ""
    parts = [pr_header(st), commits_block(st), f"Files:\n{listing}", components_block(st),
             f"Diff (new line numbers):\n{diffs}{note}"]
    return _wrap("\n\n".join(p for p in parts if p))


def _signals(st: dict, paths: set[str], cats: set[str]) -> str:
    rows = [f"- {f['path']}:{f.get('line') or '-'} [{f['rule']}] {f['title']}"
            for f in (st.get("code_findings") or []) if f.get("path") in paths and f["cat"] in cats]
    return "\n".join(rows[:25]) or "(none)"


def reviewer_input(st: dict, role: str, paths: list[str]) -> tuple[str, list[str]]:
    files = [f for f in active_files(st) if f.path in set(paths)]
    diffs, skipped = pack_diffs(files, ROLE_CHAR_BUDGET[role], context=3)
    tri = st.get("triage") or {}
    parts = [pr_header(st)]
    if tri.get("summary"):
        parts.append(f"Change summary: {tri['summary']}")
    if role == "security":
        parts.append("Scanner signals (verify, don't repeat false positives):\n"
                     + _signals(st, set(paths), {"security"}))
    if role == "maintainability":
        parts.append("Duplicate blocks found by scanner:\n" + _signals(st, set(paths), {"duplication"}))
        if conv := (st.get("conventions") or "").strip():
            parts.append(f"Repository conventions (excerpt):\n{conv[:2500]}")
    parts.append(f"Diff (new line numbers; '+' = added):\n{diffs}")
    if existing := threads_block(st, set(paths)):
        parts.append(existing)
    return _wrap("\n\n".join(parts)), skipped


def test_gap_input(st: dict) -> str:
    cov, ci = st.get("coverage") or {}, st.get("ci") or {}
    files = {f.path: f for f in active_files(st)}
    parts = [pr_header(st)]
    if cov.get("available"):
        parts.append(f"Diff coverage: {cov.get('covered_lines')}/{cov.get('changed_lines')} changed lines covered.")
        for path, ranges in list((cov.get("uncovered") or {}).items())[:8]:
            f = files.get(path)
            if not f:
                continue
            wanted = {n for s, e in ranges for n in range(s, e + 1)}
            lines = [f"{n:>5}+ {t}" for n, t in D.added_text(f.hunks) if n in wanted]
            parts.append(f"### {path} uncovered changed lines\n" + "\n".join(lines[:60]))
    else:
        parts.append(f"Coverage: not available ({cov.get('note', '')})")
    for job in (ci.get("failed_jobs") or [])[:2]:
        parts.append(f"### CI failure: {job.get('run')} / {job.get('name')} (log tail)\n"
                     + "\n".join((job.get("log_tail") or "").splitlines()[-60:]))
    if ci.get("workflow_files"):
        parts.append("CI workflow files:\n" + "\n".join(ci["workflow_files"]))
    return _wrap("\n\n".join(parts))[:ROLE_CHAR_BUDGET["test_gap"]]


def verify_input(st: dict, candidates: list[dict]) -> str:
    files = {f.path: f for f in active_files(st)}
    contents = (st.get("contents") or {})
    blocks = []
    for c in candidates:
        path, line = c.get("path"), c.get("line") or 0
        text = contents.get(path)
        if text and line:
            src = text.splitlines()
            lo, hi = max(1, line - 8), min(len(src), line + 8)
            window = "\n".join(f"{n:>5}{'>' if n == line else ' '} {src[n - 1]}" for n in range(lo, hi + 1))
        elif path in files:
            window = D.compact(path, files[path].hunks, 4)[:1500]
        else:
            window = "(code unavailable)"
        blocks.append(f"[{c['id']}] {c['sev']} {path}:{line} — {c['title']}\nClaim: {c.get('impact', '')}\n"
                      f"Code:\n{window}")
    return _wrap("\n\n".join(blocks))[:ROLE_CHAR_BUDGET["verify"]]
