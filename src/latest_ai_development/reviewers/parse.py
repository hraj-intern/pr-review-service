"""Deterministic parsing/validation of model output. Models are not trusted to follow the
format or to quote real code, so everything is checked against the actual diff."""

from __future__ import annotations

import json
import re
from typing import Any, cast

from ..analyzers import diff as D
from ..schemas import SEVERITY_ORDER, Category, FileChange, Finding, Severity

ROLE_CATEGORY: dict[str, Category] = {"correctness": "correctness", "security": "security",
                                      "maintainability": "maintainability", "test_gap": "test_ci"}
_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.M)


def extract_json(text: str | None, expect: str | None = None) -> Any:
    """Parse model output tolerant of fences and surrounding prose/reasoning. When `expect` is
    given, prefer the first decodable object containing that key (reasoning text may contain
    other braces)."""
    if not text:
        return None
    t = _FENCE.sub("", text.strip())
    try:
        whole = json.loads(t)
        if expect is None or (isinstance(whole, dict) and (expect in whole or "error" in whole
                                                           or "skipped" in whole)):
            return whole
    except json.JSONDecodeError:
        pass
    dec = json.JSONDecoder()
    first = None
    for i, ch in enumerate(t):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(t, i)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
        if expect is None or expect in obj:
            return obj
        first = first or obj
    return first


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").strip().strip("`").lstrip("+").strip()).lower()


def _locate(evidence: str, f: FileChange) -> tuple[int | None, str]:
    """Find the evidence among added lines first, then any diff line. -> (line, where)."""
    ev = _norm(evidence)
    if len(ev) < 4:
        return None, "none"
    for n, t in D.added_text(f.hunks):
        nt = _norm(t)
        if nt and (ev in nt or (len(nt) >= 8 and nt in ev)):
            return n, "added"
    for h in f.hunks:
        for k, ln, t in h.lines:
            if k == " " and ln is not None and ev in _norm(t):
                return ln, "context"
    return None, "none"


def parse_findings(role: str, text: str | None, files: list[FileChange],
                   allowed_paths: set[str]) -> tuple[list[Finding], dict]:
    """-> (findings, status). status: {"ok": bool, "error"?, "raw_count", "dropped"}."""
    data = extract_json(text, "findings")
    if isinstance(data, dict) and data.get("error"):
        return [], {"ok": False, "error": data["error"], "detail": data.get("detail", "")}
    if not isinstance(data, dict) or not isinstance(data.get("findings"), list):
        return [], {"ok": False, "error": "unparseable"}
    by_path = {f.path: f for f in files}
    out: list[Finding] = []
    dropped = 0
    for item in data["findings"][:15]:
        if not isinstance(item, dict):
            dropped += 1
            continue
        path = str(item.get("path") or "").strip().lstrip("./")
        f = by_path.get(path)
        sev = str(item.get("sev") or "").strip().capitalize()
        title = str(item.get("title") or "").strip()
        evidence = str(item.get("evidence") or "").strip()
        if f is None or path not in allowed_paths or sev not in SEVERITY_ORDER or not title:
            dropped += 1
            continue
        try:
            conf = min(1.0, max(0.0, float(item.get("conf", 0.6))))
        except (TypeError, ValueError):
            conf = 0.6
        line, where = _locate(evidence, f)
        if line is None:
            if role == "test_gap":   # CI/test findings may legitimately lack a code quote
                line, conf = None, min(conf, 0.6)
            else:
                dropped += 1         # evidence not in the diff -> likely hallucinated
                continue
        elif where == "context":
            conf = min(conf, 0.5)    # issue in unchanged code: report, but not as a strong claim
        out.append(Finding(
            cat=ROLE_CATEGORY[role], sev=cast(Severity, sev), src="llm", rule=f"llm/{role}", path=path, line=line,
            title=title[:160], evidence=evidence[:200], impact=str(item.get("impact") or "")[:400],
            fix=str(item.get("fix") or "")[:600], example=(str(item.get("example") or "")[:800] or None),
            conf=conf))
    return out, {"ok": True, "raw_count": len(data["findings"]), "dropped": dropped, "kept": len(out)}


def parse_triage(text: str | None, files: list[FileChange]) -> dict | None:
    data = extract_json(text, "summary")
    if not isinstance(data, dict) or data.get("error") or not data.get("summary"):
        return None
    paths = {f.path for f in files}
    raw_assign = data.get("assign")
    assign: dict = raw_assign if isinstance(raw_assign, dict) else {}
    clean = {r: [p for p in (assign.get(r) or []) if isinstance(p, str) and p in paths]
             for r in ("correctness", "security", "maintainability")}
    as_list = lambda v: [str(x)[:200] for x in v][:6] if isinstance(v, list) else []  # noqa: E731
    kinds = {"module", "service", "api", "dependency", "ui", "data", "config"}
    comps = [{"name": str(c.get("name"))[:80], "kind": c.get("kind") if c.get("kind") in kinds else "module",
              "change": str(c.get("change") or "")[:200]}
             for c in (data.get("components") or []) if isinstance(c, dict) and c.get("name")][:8]
    return {"summary": str(data["summary"])[:1200], "intent": str(data.get("intent") or "")[:300],
            "impact": as_list(data.get("impact")), "concerns": as_list(data.get("concerns")),
            "components": comps, "assign": clean}


def parse_verdicts(text: str | None, ids: set[str]) -> dict[str, dict] | None:
    data = extract_json(text, "verdicts")
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), list):
        return None
    out = {}
    valid = ("confirmed", "downgrade", "false_positive")
    for v in data["verdicts"]:
        if isinstance(v, dict) and v.get("id") in ids and v.get("verdict") in valid:
            out[v["id"]] = {"verdict": v["verdict"], "reason": str(v.get("reason") or "")[:200]}
    return out
