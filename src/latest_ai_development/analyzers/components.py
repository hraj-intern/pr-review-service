"""Affected components, detected from the diff (zero tokens): modules, API endpoints,
dependencies, external imports, config/infra. The triage LLM adds services + behaviour notes."""

from __future__ import annotations

import posixpath
import re

from ..schemas import FileChange
from .filters import is_test_file

_ROUTE_RXS = [
    # Express / Fastify / Koa-router: app.get("/x", ...), router.post('/x'
    re.compile(r"""\b(?:app|router|server|api|fastify)\.(get|post|put|patch|delete|all|use)\(\s*["'`]([^"'`]+)["'`]"""),
    # FastAPI / Flask: @app.get("/x"), @router.post("/x"), @app.route("/x", methods=[...])
    re.compile(r"""@\w+\.(get|post|put|patch|delete|route)\(\s*["']([^"']+)["']"""),
    # Spring: @GetMapping("/x"), @RequestMapping(value = "/x")
    re.compile(r"""@(Get|Post|Put|Patch|Delete|Request)Mapping\(\s*(?:value\s*=\s*|path\s*=\s*)?["']([^"']+)["']"""),
]
_JS_IMPORT = re.compile(r"""(?:\bfrom\s+["']([^"'./][^"']*)["']|\brequire\(\s*["']([^"'./][^"']*)["']\s*\))""")
_PY_IMPORT = re.compile(r"^\s*(?:from\s+([a-zA-Z_][\w]*)[\w.]*\s+import|import\s+([a-zA-Z_][\w]*))")
_PKG_DEP = re.compile(r"""^\s*"(@?[\w./-]+)"\s*:\s*"([^"]+)"\s*,?\s*$""")
_REQ_DEP = re.compile(r"^\s*([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*([<>=!~]=?[^;#\s]*)?")
PY_STDLIB = {"os", "sys", "re", "json", "typing", "pathlib", "asyncio", "logging", "datetime", "time",
             "collections", "functools", "itertools", "math", "subprocess", "dataclasses", "enum",
             "hashlib", "base64", "tempfile", "shutil", "uuid", "random", "string", "io", "abc", "copy"}
CONFIG_KINDS = [
    (re.compile(r"(?i)(^|/)dockerfile|docker-compose|\.dockerignore"), "container"),
    (re.compile(r"(?i)(^|/)(helm[\w-]*|charts?|k8s|kubernetes|deploy(ment)?s?)/"), "deployment"),
    (re.compile(r"(?i)\.github/workflows/|jenkinsfile|\.gitlab-ci|azure-pipelines"), "ci"),
    (re.compile(r"(?i)(^|/)\.env|config\.(js|ts|json|ya?ml)$|settings\.py$|\.tf$"), "config"),
]
NODE_BUILTINS = {"fs", "path", "http", "https", "url", "os", "crypto", "child_process", "util", "events",
                 "stream", "zlib", "net", "tls", "dns", "assert", "buffer", "querystring", "readline"}


def _module(path: str) -> str:
    d = posixpath.dirname(path)
    parts = d.split("/") if d else []
    return "/".join(parts[:2]) if parts else "(root)"


def detect(files: list[FileChange], added: dict[str, list[tuple[int, str]]]) -> dict:
    active = [f for f in files if not f.ignored_reason]
    modules: dict[str, dict] = {}
    for f in active:
        mod_stats = modules.setdefault(_module(f.path), {"files": 0, "additions": 0, "deletions": 0, "tests": 0})
        mod_stats["files"] += 1
        mod_stats["additions"] += f.additions
        mod_stats["deletions"] += f.deletions
        mod_stats["tests"] += int(is_test_file(f.path))

    apis, deps, imports, infra = [], [], set(), []
    for f in active:
        lines = added.get(f.path, [])
        base = posixpath.basename(f.path).lower()
        for no, text in lines:
            for rx in _ROUTE_RXS:
                if (m := rx.search(text)) and m[2].startswith("/"):
                    method = m[1].upper().replace("ROUTE", "ANY")
                    apis.append({"method": method, "path": m[2], "file": f.path, "line": no})
                    break
            if f.language in ("javascript", "typescript") and (m := _JS_IMPORT.search(text)):
                pkg = (m[1] or m[2]).removeprefix("node:")
                pkg = "/".join(pkg.split("/")[:2]) if pkg.startswith("@") else pkg.split("/")[0]
                if pkg not in NODE_BUILTINS:
                    imports.add(pkg)
            elif f.language == "python" and (m := _PY_IMPORT.match(text)):
                mod = m[1] or m[2]
                if mod not in PY_STDLIB:
                    imports.add(mod)
        if base == "package.json":
            for _, text in lines:
                if (m := _PKG_DEP.match(text)) and not m[1].startswith(("name", "version", "main", "type")) \
                        and re.match(r"^[\^~<>=*\d]|^(latest|workspace:|npm:|git)", m[2]):
                    deps.append({"name": m[1], "version": m[2], "file": f.path})
        elif base.startswith("requirements") and base.endswith(".txt"):
            for _, text in lines:
                if text.strip() and not text.lstrip().startswith(("#", "-")) and (m := _REQ_DEP.match(text)):
                    deps.append({"name": m[1], "version": (m[2] or "").strip(), "file": f.path})
        for rx, kind in CONFIG_KINDS:
            if rx.search(f.path):
                infra.append({"kind": kind, "file": f.path})
                break
    dep_names = {d["name"] for d in deps}
    return {
        "modules": [{"name": k, **v} for k, v in sorted(modules.items(), key=lambda kv: -kv[1]["additions"])],
        "apis": apis[:30], "dependencies": deps[:30], "infra": infra[:20],
        "new_imports": sorted(i for i in imports if i not in dep_names)[:20],
    }
