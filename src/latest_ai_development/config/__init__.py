"""Runtime configuration.

Defaults live here; a target repo can override a subset via `.github/ai-review.yml`
(fetched from the BASE branch so a PR cannot weaken its own review).
"""

from __future__ import annotations

from typing import Literal

import yaml
from pydantic import BaseModel, Field

DEFAULT_IGNORE_GLOBS = [
    "**/package-lock.json", "**/yarn.lock", "**/pnpm-lock.yaml", "**/poetry.lock",
    "**/Pipfile.lock", "**/uv.lock", "**/Cargo.lock", "**/go.sum", "**/composer.lock",
    "**/*.min.js", "**/*.min.css", "**/*.map", "**/*.snap",
    "**/dist/**", "**/build/**", "**/vendor/**", "**/node_modules/**",
    "**/*.pb.go", "**/*_pb2.py", "**/*.generated.*", "**/migrations/*.sql",
    "**/*.png", "**/*.jpg", "**/*.jpeg", "**/*.gif", "**/*.svg", "**/*.ico", "**/*.pdf",
]

DOC_GLOBS = ["**/*.md", "**/*.rst", "**/*.txt", "**/docs/**", "**/LICENSE*", "**/CHANGELOG*"]


class Limits(BaseModel):
    max_files: int = 60                 # hard cap on files analysed per run
    max_file_bytes: int = 200_000       # skip fetching very large files
    max_patch_lines: int = 3_000        # total changed lines considered
    diff_context_lines: int = 3
    ci_wait_seconds: int = 600          # bounded wait for CI on head SHA
    ci_poll_seconds: int = 30
    ci_log_tail_lines: int = 80


class Gate(BaseModel):
    block_on: Literal["critical"] = "critical"
    override_label: str = "ai-review:override"
    skip_label: str = "skip-ai-review"


class ReviewConfig(BaseModel):
    mode: Literal["propose", "auto"] = "propose"
    ignore_globs: list[str] = Field(default_factory=lambda: list(DEFAULT_IGNORE_GLOBS))
    extra_ignore_globs: list[str] = Field(default_factory=list)
    doc_globs: list[str] = Field(default_factory=lambda: list(DOC_GLOBS))
    limits: Limits = Field(default_factory=Limits)
    gate: Gate = Field(default_factory=Gate)
    skip_bots: bool = True

    @property
    def all_ignore_globs(self) -> list[str]:
        return self.ignore_globs + self.extra_ignore_globs

    @classmethod
    def from_yaml(cls, text: str | None) -> ReviewConfig:
        """Parse repo config; invalid or empty config falls back to defaults."""
        if not text:
            return cls()
        try:
            data = yaml.safe_load(text) or {}
            if not isinstance(data, dict):
                return cls()
            return cls.model_validate(data)
        except (yaml.YAMLError, ValueError):
            return cls()


REPO_CONFIG_PATH = ".github/ai-review.yml"
MCP_IMAGE = "ghcr.io/github/github-mcp-server:v2.3.0"  # pinned; tool names differ across versions
