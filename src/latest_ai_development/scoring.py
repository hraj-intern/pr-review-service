"""Consolidation, scoring and merge readiness — pure functions, no LLM.

Gate policy (agreed): block ONLY on Critical findings that are code-detected or LLM-verified.
"""

from __future__ import annotations

import math
import re

from .schemas import SEVERITY_ORDER, Finding

WEIGHTS = {"Critical": 25.0, "High": 10.0, "Medium": 4.0, "Low": 1.0}
MAX_LOW_PER_RULE = 5          # avoid 40 identical lint nits drowning real issues
MAX_FINDINGS = 60
ABSORB_LINES = 1              # an LLM finding this close to a stronger point finding is a duplicate
# findings describing a span (not one issue on one line) must not swallow nearby specific issues
RANGE_RULES = {"coverage/uncovered", "dup/block", "tests/none-changed", "tests/deleted"}


def consolidate(findings: list[Finding], commentable: dict[str, set[int]],
                dismissed: set[str] | None = None) -> tuple[list[Finding], list[Finding]]:
    """Returns (findings, suppressed). Line numbers outside the diff are kept as file-level
    findings (line=None) — GitHub would reject them as inline comments."""
    dismissed = dismissed or set()
    suppressed: list[Finding] = []
    best: dict[tuple, Finding] = {}
    for f in findings:
        if f.fp in dismissed:
            suppressed.append(f)
            continue
        if f.path and f.line is not None and f.line not in commentable.get(f.path, set()):
            f = f.model_copy(update={"line": None, "end_line": None})
        # same location + category reported twice (e.g. pattern + linter) -> keep the stronger one
        key = (f.path, f.line, f.cat) if f.line is not None else (f.path, f.rule, f.evidence)
        cur = best.get(key)
        if cur is None or (SEVERITY_ORDER[f.sev], -f.conf) < (SEVERITY_ORDER[cur.sev], -cur.conf):
            best[key] = f

    ordered = sorted(best.values(), key=lambda f: (SEVERITY_ORDER[f.sev], f.src == "llm", -f.conf,
                                                   f.path or "", f.line or 0))
    per_rule: dict[str, int] = {}
    kept: list[Finding] = []
    anchors: list[Finding] = []
    # collected up front: dup blocks are usually Low and would be processed after the LLM claim.
    # A block covers BOTH copies (its own range and the "other" range in its evidence).
    dup_ranges = [r for d in ordered if d.rule == "dup/block" for r in dup_block_ranges(d)]
    for f in ordered:
        # the same problem re-reported by another LLM reviewer under a different category
        # (e.g. bare except as correctness + test_ci + maintainability) adds noise, not signal
        if f.src == "llm" and f.line is not None and any(
                a.path == f.path and a.line is not None and abs(a.line - f.line) <= ABSORB_LINES
                and SEVERITY_ORDER[a.sev] <= SEVERITY_ORDER[f.sev] for a in anchors):
            continue
        # an LLM "this is duplicated" finding inside a scanner-found duplicate block is the same issue
        if f.src == "llm" and f.line is not None and _is_dup_claim(f) and any(
                p == f.path and s - ABSORB_LINES <= f.line <= e + ABSORB_LINES for p, s, e in dup_ranges):
            continue
        if f.sev == "Low":
            per_rule[f.rule] = per_rule.get(f.rule, 0) + 1
            if per_rule[f.rule] > MAX_LOW_PER_RULE:
                suppressed.append(f)
                continue
        if len(kept) >= MAX_FINDINGS:
            suppressed.append(f)
            continue
        kept.append(f)
        if f.line is not None and f.rule not in RANGE_RULES:
            anchors.append(f)
    for i, f in enumerate(kept, start=1):
        f.id = f"F{i}"
    return kept, suppressed


_DUP_EVIDENCE = re.compile(r"(.+?):(\d+)-(\d+)")


def dup_block_ranges(d: Finding) -> list[tuple[str, int, int]]:
    """Both locations of a duplicate block. Evidence format is produced by analyzers.duplication:
    'a.py:1-9 ~ b.py:20-28'."""
    out = [(p, int(s), int(e)) for part in d.evidence.split(" ~ ")
           if (m := _DUP_EVIDENCE.fullmatch(part.strip())) for p, s, e in [m.groups()]]
    if not out and d.path and d.line is not None:
        out = [(d.path, d.line, d.end_line or d.line)]
    return out


def _is_dup_claim(f: Finding) -> bool:
    text = f"{f.title} {f.impact}".lower()
    return f.cat in ("maintainability", "duplication") and any(w in text for w in ("duplicat", "copy", "repeated"))


def score(findings: list[Finding], changed_lines: int) -> int:
    """100 minus confidence-weighted penalties, softened for large PRs (sqrt of size) so a big
    PR is not punished just for being big. Bounded to [0, 100]."""
    size_factor = max(1.0, math.sqrt(max(changed_lines, 1) / 200.0))
    penalty = sum(WEIGHTS[f.sev] * f.conf for f in findings) / size_factor
    # a confirmed Critical always caps the score
    cap = 40 if any(blocks(f) for f in findings) else 100
    return max(0, min(cap, round(100 - penalty)))


def blocks(f: Finding) -> bool:
    return f.sev == "Critical" and (f.src == "code" or f.verified)


def readiness(findings: list[Finding], quality: int) -> tuple[str, str]:
    """Returns (verdict, gate_state). The gate only ever fails on blocking Criticals."""
    if any(blocks(f) for f in findings):
        return "Blocked — critical issue(s) must be fixed", "failure"
    if any(f.sev in ("Critical", "High") for f in findings) or quality < 60:
        return "Changes recommended before merge", "success"
    if quality < 80:
        return "Mergeable with minor improvements", "success"
    return "Ready to merge", "success"
