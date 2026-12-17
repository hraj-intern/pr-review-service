"""File classification: ignore globs, docs-only detection, language, test-file detection."""

from __future__ import annotations

import fnmatch
import posixpath

LANG_BY_EXT = {
    ".py": "python", ".js": "javascript", ".jsx": "javascript", ".mjs": "javascript",
    ".cjs": "javascript", ".ts": "typescript", ".tsx": "typescript", ".java": "java",
    ".kt": "kotlin", ".go": "go", ".rb": "ruby", ".php": "php", ".cs": "csharp",
    ".rs": "rust", ".c": "c", ".h": "c", ".cpp": "cpp", ".hpp": "cpp", ".scala": "scala",
    ".swift": "swift", ".sql": "sql", ".sh": "shell", ".yml": "yaml", ".yaml": "yaml",
    ".tf": "terraform", ".json": "json", ".toml": "toml", ".ini": "ini", ".env": "dotenv",
}
SPECIAL_NAMES = {"dockerfile": "docker", ".env": "dotenv", "makefile": "make"}


def matches(path: str, globs: list[str]) -> bool:
    path = path.replace("\\", "/")
    return any(fnmatch.fnmatch(path, g) or g.startswith("**/") and fnmatch.fnmatch(path, g[3:]) for g in globs)


def language(path: str) -> str | None:
    base = posixpath.basename(path).lower()
    if base in SPECIAL_NAMES:
        return SPECIAL_NAMES[base]
    if base.startswith(".env"):
        return "dotenv"
    return LANG_BY_EXT.get(posixpath.splitext(base)[1])


def is_test_file(path: str) -> bool:
    p = path.lower().replace("\\", "/")
    base = posixpath.basename(p)
    return (
        "/tests/" in f"/{p}" or "/test/" in f"/{p}" or "/__tests__/" in f"/{p}" or "/spec/" in f"/{p}"
        or base.startswith("test_") or base.endswith(("_test.py", "_test.go", "test.java"))
        or ".test." in base or ".spec." in base
    )
