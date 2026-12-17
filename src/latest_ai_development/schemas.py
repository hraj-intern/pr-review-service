"""Typed data contracts shared by all stages.

Session state stores the `model_dump()` of these models so it stays JSON-serialisable
(required for persisting it into the hidden comment state and ADK session services).
"""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import BaseModel, Field

Severity = Literal["Critical", "High", "Medium", "Low"]
Category = Literal["correctness", "security", "maintainability", "style", "duplication", "test_ci"]
SEVERITY_ORDER: dict[str, int] = {"Critical": 0, "High": 1, "Medium": 2, "Low": 3}


class PRRef(BaseModel):
    owner: str
    repo: str
    number: int

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}#{self.number}"


class Hunk(BaseModel):
    header: str
    new_start: int
    new_count: int
    lines: list[tuple[str, int | None, str]]  # (kind ' '|'+'|'-', new_line_no, text)


class FileChange(BaseModel):
    path: str
    status: str                       # added | modified | removed | renamed
    additions: int = 0
    deletions: int = 0
    language: str | None = None
    hunks: list[Hunk] = Field(default_factory=list)
    added_lines: list[int] = Field(default_factory=list)   # new-side line numbers
    ignored_reason: str | None = None
    risk_tags: list[str] = Field(default_factory=list)


class Finding(BaseModel):
    id: str = ""                      # assigned at consolidation (F1, F2, ...)
    cat: Category
    sev: Severity
    src: Literal["code", "llm"] = "code"
    rule: str                         # stable rule key, part of the fingerprint
    path: str | None = None
    line: int | None = None
    end_line: int | None = None
    title: str
    evidence: str = ""
    impact: str = ""
    fix: str = ""
    example: str | None = None
    conf: float = 1.0
    verified: bool = False

    @property
    def fp(self) -> str:
        """Fingerprint stable across pushes: path + rule + normalised evidence (not line no)."""
        norm = " ".join(self.evidence.split()).lower()
        raw = f"{self.path}|{self.rule}|{norm}"
        return hashlib.sha1(raw.encode()).hexdigest()[:12]


class CoverageResult(BaseModel):
    available: bool = False
    source: str | None = None         # artifact / file name the data came from
    changed_lines: int = 0
    covered_lines: int = 0
    uncovered: dict[str, list[tuple[int, int]]] = Field(default_factory=dict)  # path -> ranges
    note: str = ""

    @property
    def percent(self) -> float | None:
        if not self.available or self.changed_lines == 0:
            return None
        return round(100.0 * self.covered_lines / self.changed_lines, 1)


class CIInfo(BaseModel):
    status: Literal["passed", "failed", "pending", "unavailable"] = "unavailable"
    checks: list[dict] = Field(default_factory=list)       # name, status, conclusion
    failed_jobs: list[dict] = Field(default_factory=list)  # name, log_tail
    note: str = ""
    configured: str = ""     # CI detected in the repo, e.g. "GitHub Actions: build"; "" = none
