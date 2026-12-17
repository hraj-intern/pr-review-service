"""Coverage report parsing + diff coverage.

Supported: lcov (`lcov.info`), Cobertura XML (`coverage.xml`, `cobertura*.xml`), Istanbul
(`coverage-final.json`), coverage.py JSON (`coverage.json`). The agent never runs tests; it only
reads what CI produced. Artifacts come from CI that executed PR code, so treat them as untrusted:
size caps upstream; the bundled expat (>= 2.4.1) rejects entity-expansion attacks.
"""

from __future__ import annotations

import json
import posixpath
import xml.etree.ElementTree as ET

from ..schemas import CoverageResult

# path -> {line: hits}
LineHits = dict[str, dict[int, int]]

COVERAGE_NAMES = ("lcov.info", "coverage.xml", "coverage-final.json", "coverage.json")


def is_coverage_file(name: str) -> bool:
    base = posixpath.basename(name.replace("\\", "/")).lower()
    return base in COVERAGE_NAMES or (base.startswith("cobertura") and base.endswith(".xml")) \
        or base.endswith(".lcov")


def parse_lcov(text: str) -> LineHits:
    out: LineHits = {}
    cur: dict[int, int] | None = None
    for line in text.splitlines():
        if line.startswith("SF:"):
            cur = out.setdefault(line[3:].strip().replace("\\", "/"), {})
        elif line.startswith("DA:") and cur is not None:
            parts = line[3:].split(",")
            try:
                cur[int(parts[0])] = max(cur.get(int(parts[0]), 0), int(float(parts[1])))
            except (ValueError, IndexError):
                continue
        elif line.startswith("end_of_record"):
            cur = None
    return out


def parse_cobertura(text: str) -> LineHits:
    root = ET.fromstring(text)
    sources = [s.text.strip().replace("\\", "/") for s in root.iter("source") if s.text]
    out: LineHits = {}
    for cls in root.iter("class"):
        fn = (cls.get("filename") or "").replace("\\", "/")
        if not fn:
            continue
        if sources and not fn.startswith("/"):
            fn = posixpath.join(sources[0], fn) if sources[0] not in (".", "") else fn
        hits = out.setdefault(fn, {})
        for ln in cls.iter("line"):
            try:
                n, h = int(ln.get("number", "0")), int(float(ln.get("hits", "0")))
            except ValueError:
                continue
            hits[n] = max(hits.get(n, 0), h)
    return out


def parse_istanbul(data: dict) -> LineHits:
    out: LineHits = {}
    for path, fc in data.items():
        if not isinstance(fc, dict) or "statementMap" not in fc:
            continue
        hits = out.setdefault((fc.get("path") or path).replace("\\", "/"), {})
        for sid, loc in fc["statementMap"].items():
            start, end = loc["start"]["line"], loc["end"]["line"]
            count = int(fc.get("s", {}).get(sid, 0))
            for n in range(start, end + 1):
                hits[n] = max(hits.get(n, 0), count)
    return out


def parse_coveragepy_json(data: dict) -> LineHits:
    out: LineHits = {}
    for path, fc in (data.get("files") or {}).items():
        hits = {n: 1 for n in fc.get("executed_lines", [])}
        hits.update({n: 0 for n in fc.get("missing_lines", [])})
        out[path.replace("\\", "/")] = hits
    return out


def parse_any(name: str, content: bytes) -> LineHits:
    text = content.decode("utf-8", errors="replace")
    base = posixpath.basename(name).lower()
    if base.endswith((".info", ".lcov")):
        return parse_lcov(text)
    if base.endswith(".xml"):
        return parse_cobertura(text)
    if base.endswith(".json"):
        data = json.loads(text)
        if isinstance(data, dict) and "files" in data and "meta" in data:
            return parse_coveragepy_json(data)
        return parse_istanbul(data) if isinstance(data, dict) else {}
    return {}


def resolve(report_path: str, repo_paths: set[str]) -> str | None:
    """Match an (often absolute, CI-runner) report path to a repo-relative path by the longest
    common path suffix; requires at least the file name plus one directory when ambiguous."""
    parts = report_path.strip("/").split("/")
    best, best_len, ties = None, 0, 0
    for rp in repo_paths:
        rparts = rp.split("/")
        k = 0
        while k < min(len(parts), len(rparts)) and parts[-1 - k] == rparts[-1 - k]:
            k += 1
        if k > best_len:
            best, best_len, ties = rp, k, 0
        elif k == best_len and k > 0:
            ties += 1
    if best_len == 0 or (ties and best_len < 2):
        return None
    return best


def _ranges(nums: list[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for n in sorted(nums):
        if out and n == out[-1][1] + 1:
            out[-1] = (out[-1][0], n)
        else:
            out.append((n, n))
    return out


def diff_coverage(reports: dict[str, LineHits], changed: dict[str, list[int]]) -> CoverageResult:
    """`changed`: repo path -> added line numbers (source files only, tests excluded)."""
    merged: dict[str, dict[int, int]] = {}
    for hits_by_file in reports.values():
        for rpath, hits in hits_by_file.items():
            if (repo_path := resolve(rpath, set(changed))) is None:
                continue
            m = merged.setdefault(repo_path, {})
            for n, h in hits.items():
                m[n] = max(m.get(n, 0), h)

    res = CoverageResult(available=True, source=", ".join(sorted(reports)) or None)
    untracked = []
    for path, lines in changed.items():
        if path not in merged:
            untracked.append(path)
            continue
        hits = merged[path]
        executable = [n for n in lines if n in hits]   # blank/comment lines are not in reports
        uncovered = [n for n in executable if hits[n] == 0]
        res.changed_lines += len(executable)
        res.covered_lines += len(executable) - len(uncovered)
        if uncovered:
            res.uncovered[path] = _ranges(uncovered)
    if untracked:
        res.note = "Not in coverage report (never imported/executed by tests?): " + ", ".join(sorted(untracked))
    return res
