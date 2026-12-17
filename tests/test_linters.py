import os
import shutil
from pathlib import Path

import pytest

from latest_ai_development.analyzers import linters

# real output shape from Biome 2.6 `lint --reporter=json`
REPORT = {"summary": {}, "command": "lint", "diagnostics": [
    {"severity": "warning", "message": "This variable x is unused.", "category": "lint/correctness/noUnusedVariables",
     "location": {"path": "src\\a.js", "start": {"line": 1, "column": 7}, "end": {"line": 1, "column": 8}}},
    {"severity": "error", "message": "eval() exposes to security risks", "category": "lint/security/noGlobalEval",
     "location": {"path": "src\\a.js", "start": {"line": 3, "column": 1}}},
    {"severity": "error", "message": "Use === instead of ==", "category": "lint/suspicious/noDoubleEquals",
     "location": {"path": "src\\a.js", "start": {"line": 9, "column": 1}}},          # not an added line
    {"severity": "error", "message": "x", "category": "lint/style/useConst",
     "location": {"path": "other/unknown.js", "start": {"line": 1}}},                # not one of our files
]}
SRC = "const x = 1;\nlet y = 2;\neval(y);\n"
FILES = {"src/a.js": (SRC, {1, 2, 3})}


def test_parse_biome_maps_rules_and_filters_to_added_lines():
    got = linters.parse_biome(REPORT, FILES)
    assert [(f.rule, f.line, f.cat, f.sev) for f in got] == [
        ("biome/noUnusedVariables", 1, "maintainability", "Low"),
        ("biome/noGlobalEval", 3, "security", "High")]
    assert got[1].evidence == "eval(y);"


@pytest.mark.parametrize("category,expected", [
    ("lint/suspicious/noExplicitAny", ("correctness", "Medium")),
    ("lint/complexity/noForEach", ("maintainability", "Low")),
    ("lint/style/useConst", ("style", "Low")),
    ("parse", ("correctness", "High")),
])
def test_biome_category_mapping(category, expected):
    assert linters._biome_class(category) == expected


def test_lint_all_reports_coverage_honestly(monkeypatch):
    js = {"src/a.js": ("javascript", SRC, {1})}
    assert linters.lint_all(js, {})[1] == ["no JS/TS linter config in repo; JS/TS not linted"]
    assert "ESLint adapter not implemented" in linters.lint_all(js, {".eslintrc.json": "{}"})[1][0]
    monkeypatch.setattr(linters, "biome_command", lambda: None)
    assert "not installed" in linters.lint_all(js, {"biome.json": "{}"})[1][0]


def test_biome_refuses_path_traversal(monkeypatch, tmp_path):
    seen = {}

    def fake_run(cmd, cwd=None, **kw):
        class R:
            stdout, stderr = '{"diagnostics": []}', ""
        if "--version" in cmd:
            R.stdout = "Version: 2.6.11"
            return R()
        seen["files"] = sorted(str(p.relative_to(cwd)) for p in Path(cwd).rglob("*") if p.is_file())
        return R()
    monkeypatch.setattr(linters, "biome_command", lambda: ["biome"])
    monkeypatch.setattr(linters.subprocess, "run", fake_run)
    linters.biome({"../../evil.js": ("x", {1}), "src/ok.js": ("y", {1})}, "{}")
    assert "src" + os.sep + "ok.js" in seen["files"] and not any("evil" in f for f in seen["files"])


def test_biome_bad_config_is_reported_not_raised(monkeypatch):
    class R:
        stdout, stderr = "", "biome.json:1:1 extends: cannot resolve '@acme/biome-config'\n"
    monkeypatch.setattr(linters, "biome_command", lambda: ["biome"])
    monkeypatch.setattr(linters.subprocess, "run", lambda *a, **k: R())
    found, note = linters.biome({"src/a.js": (SRC, {1})}, '{"extends": ["@acme/biome-config"]}')
    assert found == [] and "could not lint with the repo config" in note and "cannot resolve" in note


def test_sanitize_repo_config_keeps_rules_drops_checkout_only_settings():
    """Seen live: the repo pins Biome 2.3.14 via $schema and uses vcs.useIgnoreFile; CLI 2.6 refused it."""
    import json
    repo_cfg = json.dumps({"$schema": "https://biomejs.dev/schemas/2.3.14/schema.json",
                           "vcs": {"enabled": True, "clientKind": "git", "useIgnoreFile": True},
                           "files": {"ignoreUnknown": False, "includes": ["src/**"]},
                           "linter": {"enabled": True, "rules": {"recommended": True}}})
    cfg, pinned = linters.sanitize_biome_config(repo_cfg)
    d = json.loads(cfg)
    assert pinned == "2.3.14" and "vcs" not in d and "$schema" not in d and d["root"] is True
    assert d["linter"]["rules"] == {"recommended": True} and d["files"] == {"ignoreUnknown": False}
    assert linters.sanitize_biome_config("// jsonc\n{}") == ("// jsonc\n{}", None)


def test_config_notices_are_not_findings():
    rep = {"diagnostics": [{"category": "deserialize", "message": "deprecated",
                            "location": {"path": "src\\a.js", "start": {"line": 1}}}]}
    assert linters.parse_biome(rep, FILES) == []


BIOME = os.environ.get("AI_REVIEW_BIOME") or shutil.which("biome")


@pytest.mark.skipif(not BIOME, reason="biome binary not available")
def test_real_biome_with_the_real_repo_config():
    """The NOVA-YIELD-FRONTEND biome.json as committed (pinned to an older Biome)."""
    import json
    repo_cfg = json.dumps({"$schema": "https://biomejs.dev/schemas/2.3.14/schema.json",
                           "vcs": {"enabled": True, "clientKind": "git", "useIgnoreFile": True},
                           "files": {"ignoreUnknown": False},
                           "linter": {"enabled": True, "rules": {"recommended": True}}})
    found, note = linters.biome({"server.js": ("let x = 1;\nif (x == 2) { console.log(x) }\n", {1, 2})}, repo_cfg)
    assert note.startswith("Biome: 1 file(s)") and "repo pins 2.3.14" in note, note
    assert any(f.rule == "biome/noDoubleEquals" and f.line == 2 for f in found)


@pytest.mark.skipif(not BIOME, reason="biome binary not available")
def test_real_biome_end_to_end():
    cfg = '{"root": true, "linter": {"enabled": true, "rules": {"recommended": true}}}'
    files = {"src/components/T.tsx": ('export function T(){ var a = 1; return <div dangerouslySetInnerHTML={{__html: "x"}} /> }\n',
                                      {1})}
    found, note = linters.biome(files, cfg)
    assert note.startswith("Biome:"), note
    # which rules are "recommended" varies by Biome version; assert real diagnostics came through
    assert found and all(f.rule.startswith("biome/") and f.line == 1 for f in found)
    assert any(f.rule == "biome/noUnusedVariables" for f in found)
