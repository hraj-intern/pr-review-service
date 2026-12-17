"""Prompts, loaded from config/agents.yaml (the template's "agents own prompts" contract).

Shared contract for all reviewers: return ONLY JSON
{"findings":[{"path","line","sev","title","evidence","impact","fix","example","conf"}]}
`evidence` must be copied verbatim from a diff line; the parser drops findings whose evidence
is not in the diff (cheap hallucination guard).
"""

from __future__ import annotations

from pathlib import Path

import yaml

AGENTS_YAML = Path(__file__).resolve().parents[1] / "config" / "agents.yaml"
REVIEWER_ROLES = ("correctness", "security", "maintainability", "test_gap")


def _load(path: Path = AGENTS_YAML) -> tuple[dict, dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    shared, agents = data.get("shared") or {}, data.get("agents") or {}
    missing = [a for a in ("triage", "verify", "explain", *REVIEWER_ROLES) if not (agents.get(a) or {}).get("prompt")]
    if missing:
        raise ValueError(f"{path.name}: agents without a prompt: {', '.join(missing)}")
    return shared, agents


def _fill(text: str, shared: dict) -> str:
    # str.replace, not str.format: prompts contain literal JSON braces
    for name in ("untrusted", "rubric", "scope"):
        text = text.replace("{" + name + "}", shared.get(name, ""))
    return text


_SHARED, _AGENTS = _load()

RUBRIC: str = _SHARED["rubric"]
UNTRUSTED: str = _SHARED["untrusted"]
OUTPUT: str = _SHARED["output"]
SCOPE: str = _SHARED["scope"]
TRIAGE: str = _fill(_AGENTS["triage"]["prompt"], _SHARED)
ROLES: dict[str, str] = {r: _fill(_AGENTS[r]["prompt"], _SHARED) for r in REVIEWER_ROLES}
VERIFY: str = _fill(_AGENTS["verify"]["prompt"], _SHARED)
EXPLAIN: str = _fill(_AGENTS["explain"]["prompt"], _SHARED)


def reviewer_system(role: str, max_findings: int) -> str:
    return "\n\n".join([ROLES[role], SCOPE, UNTRUSTED, RUBRIC,
                        OUTPUT.replace("{max_findings}", str(max_findings))])
