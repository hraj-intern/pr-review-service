"""Stage 3: zero-token analysis — secrets, insecure patterns, linters, duplication, risk tags,
test heuristics, coverage gaps. Output feeds the report directly and (from P3) the LLM triage."""

from __future__ import annotations

from google.adk.agents.invocation_context import InvocationContext

from ..analyzers import ci as CI
from ..analyzers import components, duplication, linters, patterns, risk, secrets
from ..analyzers import diff as D
from ..analyzers.filters import is_test_file
from ..schemas import CoverageResult, FileChange, Finding
from .base import Stage


def coverage_findings(cov: CoverageResult, files: dict[str, FileChange]) -> list[Finding]:
    out: list[Finding] = []
    for path, ranges in cov.uncovered.items():
        n = sum(e - s + 1 for s, e in ranges)
        risky = bool(set(files[path].risk_tags) & risk.SECURITY_TAGS) if path in files else False
        span = ", ".join(f"{s}-{e}" if s != e else str(s) for s, e in ranges[:6])
        out.append(Finding(
            cat="test_ci", sev="High" if risky and n >= 5 else "Medium" if n >= 10 else "Low",
            rule="coverage/uncovered", path=path, line=ranges[0][0], end_line=ranges[0][1],
            title=f"{n} changed line(s) not covered by tests", evidence=f"{path}: lines {span}",
            impact="These changes are not exercised by CI tests" + (" in a security-sensitive area." if risky else "."),
            fix="Add tests that execute these lines (happy path and failure path).", conf=0.95))
    return out


class PreAnalysisStage(Stage):
    async def process(self, ctx: InvocationContext):
        st = ctx.session.state
        files = [FileChange.model_validate(f) for f in st["files"]]
        contents: dict[str, str] = (st.get("contents") or {})
        active = [f for f in files if not f.ignored_reason]
        added_text = {f.path: D.added_text(f.hunks) for f in active}

        findings: list[Finding] = []
        for f in active:
            lines = added_text[f.path]
            f.risk_tags = risk.tag(f.path, [t for _, t in lines])
            findings += secrets.scan(f.path, lines)
            findings += patterns.scan(f.path, f.language, lines)
        lintable = {f.path: (f.language, contents[f.path], set(f.added_lines)) for f in active if f.path in contents}
        lint_found, lint_notes = linters.lint_all(lintable, st.get("lint_configs") or {})
        findings += lint_found

        src_added = {p: t for p, t in added_text.items() if not is_test_file(p)}
        dup_corpus = {p: c for p, c in {**(st.get("context_contents") or {}), **contents}.items()
                      if not is_test_file(p)}
        findings += duplication.find_duplicates(src_added, dup_corpus)
        findings += CI.test_heuristics(files, added_text)
        by_path = {f.path: f for f in active}
        findings += coverage_findings(CoverageResult.model_validate(st.get("coverage") or {}), by_path)

        tagged = {f.path: f for f in files}
        delta = {"files": [tagged[f.path].model_dump() for f in files],
                 "code_findings": [x.model_dump() for x in findings], "lint_notes": lint_notes,
                 "components": components.detect(files, added_text)}
        return delta, (f"Pre-analysis: {len(findings)} code-detected finding(s), 0 LLM tokens"
                       + (f" ({'; '.join(lint_notes)})" if lint_notes else "") + ".")
