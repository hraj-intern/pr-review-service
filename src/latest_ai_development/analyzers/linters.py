"""Linter adapters run on head file contents (written to an isolated temp dir; PR code is never
executed). Only findings on added lines are kept so authors are not blamed for pre-existing issues.

* ruff (Python): config discovered from the working directory, which in CI is the BASE checkout.
* Biome (JS/TS): runs only when the repository has a Biome config (fetched from the BASE branch),
  so we never impose a style the repo doesn't use. One batched process per review.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from ..schemas import Category, Finding, Severity

# ruff code prefix -> (category, severity)
RUFF_MAP: list[tuple[str, Category, Severity]] = [
    ("F821", "correctness", "High"),     # undefined name
    ("F811", "correctness", "Medium"),   # redefinition of unused name
    ("F8", "correctness", "Medium"),
    ("F401", "maintainability", "Low"),  # unused import
    ("F841", "maintainability", "Low"),  # unused variable
    ("F", "maintainability", "Low"),
    ("E9", "correctness", "High"),       # syntax errors
    ("E722", "correctness", "Medium"),   # bare except — same category as our pattern, so it dedupes
    ("B", "correctness", "Medium"),      # bugbear, if enabled by repo config
    ("S", "security", "Medium"),         # bandit rules, if enabled by repo config
]

# Biome category "lint/<group>/<rule>" -> (category, severity); specific rules first
BIOME_RULES: dict[str, tuple[Category, Severity]] = {
    "noUndeclaredVariables": ("correctness", "High"),
    "noUnusedVariables": ("maintainability", "Low"),
    "noUnusedImports": ("maintainability", "Low"),
    "noGlobalEval": ("security", "High"),
    "noDangerouslySetInnerHtml": ("security", "Medium"),
    "noDoubleEquals": ("correctness", "Low"),
}
BIOME_GROUPS: dict[str, tuple[Category, Severity]] = {
    "correctness": ("correctness", "Medium"), "suspicious": ("correctness", "Medium"),
    "security": ("security", "High"), "complexity": ("maintainability", "Low"),
    "performance": ("maintainability", "Low"), "a11y": ("maintainability", "Low"),
    "style": ("style", "Low"), "nursery": ("style", "Low"),
}
BIOME_CONFIG_FILES = ("biome.json", "biome.jsonc")
ESLINT_CONFIG_FILES = ("eslint.config.js", "eslint.config.mjs", "eslint.config.cjs", ".eslintrc",
                       ".eslintrc.js", ".eslintrc.cjs", ".eslintrc.json", ".eslintrc.yml")
JS_LANGS = {"javascript", "typescript"}


def _classify(code: str) -> tuple[Category, Severity]:
    for prefix, cat, sev in RUFF_MAP:
        if code.startswith(prefix):
            return cat, sev
    return "style", "Low"


def ruff(path: str, content: str, added: set[int], timeout: int = 30) -> list[Finding]:
    try:
        proc = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--output-format", "json", "--no-fix",
             "--stdin-filename", path, "-"],
            input=content, capture_output=True, text=True, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return []
    try:
        items = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError:
        return []
    out = []
    lines = content.splitlines()
    for it in items:
        row = (it.get("location") or {}).get("row")
        if row not in added:
            continue
        code = it.get("code") or "E999"
        cat, sev = _classify(code)
        out.append(Finding(
            cat=cat, sev=sev, rule=f"ruff/{code}", path=path, line=row,
            title=f"{code}: {it.get('message', '')}",
            evidence=lines[row - 1].strip()[:200] if row <= len(lines) else "",
            fix=((it.get("fix") or {}).get("message") or "See ruff docs for " + code),
            conf=0.9))
    return out


# ---------------- Biome ----------------
def biome_command() -> list[str] | None:
    """AI_REVIEW_BIOME (explicit path) > biome on PATH > none. Never auto-downloads at review time."""
    if explicit := os.environ.get("AI_REVIEW_BIOME"):
        return [explicit]
    for name in ("biome", "biome.cmd"):
        if found := shutil.which(name):
            return [found]
    return None


def _biome_class(category: str) -> tuple[Category, Severity]:
    parts = category.split("/")
    if parts[0] == "parse" or "parse" in parts[0]:
        return "correctness", "High"
    rule = parts[-1] if parts else ""
    if rule in BIOME_RULES:
        return BIOME_RULES[rule]
    group = parts[1] if len(parts) > 2 else ""
    return BIOME_GROUPS.get(group, ("style", "Low"))


def parse_biome(report: dict, files: dict[str, tuple[str, set[int]]]) -> list[Finding]:
    """`files`: repo path -> (content, added lines). Biome reports paths relative to the workdir."""
    by_rel = {p.replace("\\", "/"): p for p in files}
    out: list[Finding] = []
    for d in report.get("diagnostics") or []:
        loc = d.get("location") or {}
        rel = str(loc.get("path") or "").replace("\\", "/")
        path = by_rel.get(rel) or next((p for r, p in by_rel.items() if rel.endswith(r)), None)
        line = (loc.get("start") or {}).get("line")
        if path is None or line not in files[path][1]:
            continue
        category = d.get("category") or "lint"
        if not (category.startswith("lint/") or category.startswith("parse")):
            continue    # config/deserialize notices, not code issues
        cat, sev = _biome_class(category)
        rule = category.split("/")[-1]
        msg = d.get("message") or d.get("description") or rule
        src_lines = files[path][0].splitlines()
        out.append(Finding(
            cat=cat, sev=sev, rule=f"biome/{rule}", path=path, line=line,
            title=f"{rule}: {msg}"[:160],
            evidence=src_lines[line - 1].strip()[:200] if line <= len(src_lines) else "",
            fix=f"See Biome rule `{rule}`.", conf=0.9))
    return out


def sanitize_biome_config(text: str) -> tuple[str, str | None]:
    """Keep the repo's lint rules; drop settings that only work in a full checkout (`vcs` needs a
    git dir; `$schema` pins a Biome version and newer CLIs reject a mismatch). -> (config, pinned)"""
    try:
        cfg = json.loads(text)
    except json.JSONDecodeError:
        return text, None   # biome.jsonc with comments: pass through, Biome reports problems itself
    if not isinstance(cfg, dict):
        return text, None
    pinned = None
    schema = cfg.pop("$schema", None)
    if isinstance(schema, str) and (m := re.search(r"/schemas/([\d.]+)/", schema)):
        pinned = m[1]
    cfg.pop("vcs", None)
    files = cfg.get("files")
    if isinstance(files, dict):     # include/ignore globs refer to the real tree, not our temp copy
        for k in ("includes", "include", "ignore", "experimentalScannerIgnores"):
            files.pop(k, None)
    cfg["root"] = True
    return json.dumps(cfg), pinned


def biome_version(cmd: list[str]) -> str | None:
    try:
        out = subprocess.run([*cmd, "--version"], capture_output=True, text=True, timeout=30,
                             check=False).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    m = re.search(r"(\d+\.\d+\.\d+)", out or "")
    return m[1] if m else None


def biome(files: dict[str, tuple[str, set[int]]], config: str, timeout: int = 90) -> tuple[list[Finding], str]:
    """Lint all JS/TS files in one process. Returns (findings, status note)."""
    cmd = biome_command()
    if cmd is None:
        return [], "Biome config found but `biome` is not installed on the runner"
    config, pinned = sanitize_biome_config(config)
    ran = biome_version(cmd)
    version_note = f" (repo pins {pinned}, ran {ran})" if pinned and ran and pinned != ran else ""
    with tempfile.TemporaryDirectory(prefix="ai-review-biome-") as tmp:
        root = Path(tmp)
        for path, (content, _) in files.items():
            dest = (root / path).resolve()
            if root.resolve() not in dest.parents:      # path traversal from a hostile file name
                continue
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(content, encoding="utf-8")
        (root / "biome.json").write_text(config, encoding="utf-8")
        try:
            proc = subprocess.run([*cmd, "lint", "--reporter=json", "--max-diagnostics=500",
                                   f"--config-path={root}", "."], cwd=root, capture_output=True,
                                  text=True, encoding="utf-8", timeout=timeout, check=False)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return [], f"Biome failed to run ({type(exc).__name__})"
    try:
        report = json.loads(proc.stdout or "")
    except json.JSONDecodeError:
        # usually an invalid/unsupported repo config (e.g. `extends` of a package we don't install)
        first = [ln for ln in (proc.stderr or "").splitlines() if ln.strip() and "━" not in ln][:2]
        detail = " ".join(first)[:160] or "no output"
        return [], f"Biome could not lint with the repo config{version_note} ({detail})"
    found = parse_biome(report, files)
    return found, f"Biome: {len(files)} file(s){version_note}"


def lint_all(active: dict[str, tuple[str | None, str, set[int]]], lint_configs: dict[str, str]
             ) -> tuple[list[Finding], list[str]]:
    """`active`: path -> (language, content, added lines). Returns (findings, status notes)."""
    findings: list[Finding] = []
    notes: list[str] = []
    py = {p: v for p, v in active.items() if v[0] == "python"}
    for path, (_, content, added) in py.items():
        findings += ruff(path, content, added)
    if py:
        notes.append(f"ruff: {len(py)} file(s)")
    js = {p: (c, a) for p, (lang, c, a) in active.items() if lang in JS_LANGS}
    if js:
        cfg_name = next((n for n in BIOME_CONFIG_FILES if n in lint_configs), None)
        if cfg_name:
            got, note = biome(js, lint_configs[cfg_name])
            findings += got
            notes.append(note)
        elif any(n in lint_configs for n in ESLINT_CONFIG_FILES):
            notes.append("ESLint config found — ESLint adapter not implemented yet; JS/TS not linted")
        else:
            notes.append("no JS/TS linter config in repo; JS/TS not linted")
    return findings, notes


# kept for single-file callers/tests
ADAPTERS = {"python": ruff}


def lint(path: str, lang: str | None, content: str, added: set[int]) -> list[Finding]:
    fn = ADAPTERS.get(lang or "")
    return fn(path, content, added) if fn else []
