from latest_ai_development.analyzers import components
from latest_ai_development.schemas import FileChange


def fc(path, lang=None, adds=5, ignored=None):
    return FileChange(path=path, status="modified", additions=adds, deletions=1, language=lang, ignored_reason=ignored)


def test_detects_apis_deps_imports_infra_and_modules():
    files = [fc("server.js", "javascript", 26), fc("src/components/YieldTable.tsx", "typescript", 51),
             fc("package.json", "json", 2), fc("app/api.py", "python", 10), fc("helm_chart/values.yaml", "yaml"),
             fc("Dockerfile", "docker"), fc("requirements.txt", None, 2), fc("yarn.lock", ignored="ignored by glob")]
    added = {
        "server.js": [(1, 'import { execSync } from "node:child_process";'), (2, 'import fs from "node:fs";'),
                      (3, 'app.get("/api/yields", (req, res) => {'), (4, "router.post('/api/yields/:id', h)"),
                      (5, 'const axios = require("axios");')],
        "src/components/YieldTable.tsx": [(1, 'import { useState } from "react";'),
                                          (2, 'import { z } from "@tanstack/react-query/build";')],
        "package.json": [(10, '    "axios": "^1.7.2",'), (11, '    "name": "react19",')],
        "app/api.py": [(1, "import os"), (2, "from fastapi import APIRouter"), (3, '@router.get("/health")'),
                       (4, "import requests")],
        "requirements.txt": [(1, "fastapi==0.115.0"), (2, "# comment"), (3, "requests[socks]>=2.31")],
    }
    out = components.detect(files, added)
    assert [(a["method"], a["path"]) for a in out["apis"]] == [
        ("GET", "/api/yields"), ("POST", "/api/yields/:id"), ("GET", "/health")]
    assert [(d["name"], d["version"]) for d in out["dependencies"]] == [
        ("axios", "^1.7.2"), ("fastapi", "==0.115.0"), ("requests", ">=2.31")]
    # builtins/stdlib excluded; packages already listed as new dependencies not repeated
    assert out["new_imports"] == ["@tanstack/react-query", "react"]
    assert {i["kind"] for i in out["infra"]} == {"deployment", "container"}
    names = [m["name"] for m in out["modules"]]
    assert "(root)" in names and "src/components" in names and "yarn.lock" not in str(out)


def test_no_false_api_from_non_route_strings():
    out = components.detect([fc("a.js", "javascript")], {"a.js": [(1, 'map.get("key")'), (2, 'app.get("name")')]})
    assert out["apis"] == []
