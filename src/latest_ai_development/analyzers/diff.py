"""Unified-diff parsing for GitHub `patch` fields and compact rendering for LLM prompts."""

from __future__ import annotations

import re

from ..schemas import Hunk

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")


def parse_patch(patch: str) -> list[Hunk]:
    hunks: list[Hunk] = []
    cur: Hunk | None = None
    new_no = 0
    for raw in (patch or "").splitlines():
        if m := _HUNK.match(raw):
            new_no = int(m[3])
            cur = Hunk(header=raw, new_start=new_no,
                       new_count=int(m[4]) if m[4] is not None else 1, lines=[])
            hunks.append(cur)
            continue
        if cur is None or raw.startswith("\\"):  # "\ No newline at end of file"
            continue
        kind, text = (raw[:1] or " "), raw[1:]
        if kind == "+":
            cur.lines.append(("+", new_no, text))
            new_no += 1
        elif kind == "-":
            cur.lines.append(("-", None, text))
        else:
            cur.lines.append((" ", new_no, text))
            new_no += 1
    return hunks


def added_lines(hunks: list[Hunk]) -> list[int]:
    return [n for h in hunks for k, n, _ in h.lines if k == "+" and n is not None]


def commentable_lines(hunks: list[Hunk]) -> set[int]:
    """New-side lines GitHub accepts inline comments on (added + context inside hunks)."""
    return {n for h in hunks for k, n, _ in h.lines if k in "+ " and n is not None}


def added_text(hunks: list[Hunk]) -> list[tuple[int, str]]:
    return [(n, t) for h in hunks for k, n, t in h.lines if k == "+" and n is not None]


def is_whitespace_only(hunks: list[Hunk]) -> bool:
    removed = sorted("".join(t.split()) for h in hunks for k, _, t in h.lines if k == "-")
    added = sorted("".join(t.split()) for h in hunks for k, _, t in h.lines if k == "+")
    return bool(removed or added) and removed == added


def compact(path: str, hunks: list[Hunk], context: int = 3) -> str:
    """Render hunks with new-side line numbers, trimming context to +/- `context` lines
    around changes. This is the only diff form any LLM sees (token control)."""
    out = [f"### {path}"]
    for h in hunks:
        keep: set[int] = set()
        for i, (k, _, _) in enumerate(h.lines):
            if k != " ":
                keep.update(range(max(0, i - context), min(len(h.lines), i + context + 1)))
        prev = -2
        for i in sorted(keep):
            if i != prev + 1:
                out.append("…")
            k, n, t = h.lines[i]
            out.append(f"{'' if n is None else n:>5}{k} {t.rstrip()}")
            prev = i
    return "\n".join(out)
