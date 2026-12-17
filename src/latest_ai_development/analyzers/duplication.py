"""Duplicate-block detection via hashed windows of normalised lines.

Added code is compared against (a) other added code in the PR and (b) the full head content of
touched files, so copy-paste from existing code is caught too. The LLM maintainability reviewer
later only *explains* clusters and proposes an abstraction; finding them costs no tokens.
"""

from __future__ import annotations

import hashlib
import re

from ..schemas import Finding

WINDOW = 6
_TRIVIAL = re.compile(r"^([{}()\[\];,]|else:?|try:?|finally:?|end|pass|return;?|break;?|continue;?)$")
_IMPORT = re.compile(r"^(import |from \S+ import |#include|using |require\(|package )")
_STR = re.compile(r"(['\"]).*?\1")
_NUM = re.compile(r"\b\d+(\.\d+)?\b")


def normalise(line: str) -> str | None:
    s = line.strip()
    if not s or s.startswith(("#", "//", "/*", "*")) or _IMPORT.match(s) or _TRIVIAL.match(s):
        return None
    s = _NUM.sub("0", _STR.sub("''", s))
    s = " ".join(s.split())
    return s if len(s) >= 4 else None


def _windows(lines: list[tuple[int, str]]) -> list[tuple[str, int, int]]:
    norm = [(n, x) for n, t in lines if (x := normalise(t))]
    out = []
    for i in range(len(norm) - WINDOW + 1):
        chunk = norm[i:i + WINDOW]
        h = hashlib.sha1("\n".join(x for _, x in chunk).encode()).hexdigest()
        out.append((h, chunk[0][0], chunk[-1][0]))
    return out


def find_duplicates(added: dict[str, list[tuple[int, str]]],
                    full_files: dict[str, str] | None = None) -> list[Finding]:
    index: dict[str, list[tuple[str, int, int, bool]]] = {}
    added_ranges: dict[str, set[int]] = {p: {n for n, _ in ls} for p, ls in added.items()}
    for path, lines in added.items():
        for h, s, e in _windows(lines):
            index.setdefault(h, []).append((path, s, e, True))
    for path, text in (full_files or {}).items():
        lines = list(enumerate(text.splitlines(), start=1))
        for h, s, e in _windows(lines):
            # skip windows that are the added code itself
            if any(n in added_ranges.get(path, ()) for n in range(s, e + 1)):
                continue
            if h in index:
                index[h].append((path, s, e, False))

    # pair each added window with its first other occurrence, then merge consecutive windows
    pairs: list[tuple[str, int, int, str, int, int, bool]] = []
    for occ in index.values():
        if len(occ) < 2:
            continue
        for i, a in enumerate(occ):
            if not a[3]:
                continue
            others = [b for j, b in enumerate(occ) if j != i and not (b[0] == a[0] and b[1] <= a[2] and a[1] <= b[2])]
            if not others:
                continue
            b = others[0]
            if b[3] and (b[0], b[1]) < (a[0], a[1]):
                continue  # added-vs-added pair already recorded from the other side
            pairs.append((a[0], a[1], a[2], b[0], b[1], b[2], b[3]))

    pairs.sort()
    merged: list[list] = []
    for p in pairs:
        last = merged[-1] if merged else None
        adjacent = last and last[0] == p[0] and last[3] == p[3] \
            and p[1] <= last[2] + 1 + WINDOW and p[4] <= last[5] + 1 + WINDOW
        if last is not None and adjacent:
            last[2], last[5] = max(last[2], p[2]), max(last[5], p[5])
        else:
            merged.append(list(p))

    findings = []
    for a_path, a_s, a_e, b_path, b_s, b_e, b_added in merged:
        where = "also added in this PR" if b_added else "already exists"
        findings.append(Finding(
            cat="duplication", sev="Medium" if a_e - a_s >= 15 else "Low", rule="dup/block",
            path=a_path, line=a_s, end_line=a_e,
            title=f"Duplicated block ({a_e - a_s + 1} lines) — {where} at {b_path}:{b_s}-{b_e}",
            evidence=f"{a_path}:{a_s}-{a_e} ~ {b_path}:{b_s}-{b_e}",
            impact="Duplicated logic drifts over time; fixes must be applied in several places.",
            fix="Extract the shared logic into one function/module and call it from both places.",
            conf=0.85))
    return findings
