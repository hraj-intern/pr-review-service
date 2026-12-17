"""Dangerous-API and insecure-pattern signals on added lines.

These are signals, not verdicts: confidence is moderate and the LLM security reviewer (P3)
confirms/rejects them with context. In code-only mode they are reported as-is.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from ..schemas import Category, Finding, Severity


@dataclass(frozen=True)
class Rule:
    key: str
    langs: frozenset[str]          # empty = any language
    rx: re.Pattern
    sev: Severity
    title: str
    fix: str
    conf: float = 0.6


ANY: frozenset[str] = frozenset()
PY = frozenset({"python"})
JS = frozenset({"javascript", "typescript"})

SQL_KW = r"(SELECT|INSERT|UPDATE|DELETE|MERGE|DROP|CREATE|ALTER)\b"
RULES = [
    Rule("sql-fstring", PY, re.compile(rf"""(?i)\bf["'][^"']*{SQL_KW}[^"']*\{{"""), "High",
         "SQL built with an f-string (SQL injection risk)",
         "Use parameterised queries (e.g. cursor.execute(sql, params))."),
    Rule("sql-format", ANY, re.compile(rf"""(?i)["'][^"']*{SQL_KW}[^"']*["']\s*(%\s*[\w(]|\.format\(|\+\s*\w)"""),
         "High", "SQL built by string formatting/concatenation (SQL injection risk)",
         "Use parameterised queries or the query builder's bind parameters."),
    Rule("sql-template", JS, re.compile(rf"""(?i)`[^`]*{SQL_KW}[^`]*\$\{{"""), "High",
         "SQL built with a template literal (SQL injection risk)",
         "Use placeholders (?, $1) with the driver's parameter array."),
    Rule("eval", PY | JS, re.compile(r"(?<![\w.])(eval|exec)\s*\("), "High",
         "Dynamic code execution via eval/exec", "Avoid eval/exec; parse data explicitly."),
    Rule("new-function", JS, re.compile(r"\bnew\s+Function\s*\("), "High",
         "Dynamic code execution via new Function", "Avoid constructing code from strings."),
    Rule("shell-true", PY, re.compile(r"subprocess\.\w+\([^)]*shell\s*=\s*True"), "High",
         "subprocess with shell=True (command injection risk)",
         "Pass an argument list and keep shell=False."),
    Rule("os-system", PY, re.compile(r"\bos\.(system|popen)\s*\("), "Medium",
         "os.system/os.popen executes through a shell", "Use subprocess.run([...]) without a shell."),
    Rule("child-process-exec", JS, re.compile(r"\b(child_process\.)?exec(Sync)?\s*\(\s*[`'\"].*(\$\{|\+)"),
         "High", "Shell command built from variables (command injection risk)",
         "Use execFile/spawn with an argument array."),
    Rule("pickle-load", PY, re.compile(r"\b(pickle|cPickle|dill)\.loads?\s*\("), "Medium",
         "Unpickling can execute arbitrary code if the data is untrusted",
         "Use a safe format (JSON) for untrusted data."),
    Rule("yaml-unsafe", PY, re.compile(r"\byaml\.load\s*\((?![^)]*SafeLoader)"), "Medium",
         "yaml.load without SafeLoader", "Use yaml.safe_load."),
    Rule("verify-false", PY, re.compile(r"\bverify\s*=\s*False\b"), "High",
         "TLS certificate verification disabled", "Keep verification on; configure a CA bundle if needed."),
    Rule("tls-reject-unauth", JS, re.compile(r"rejectUnauthorized\s*:\s*false|NODE_TLS_REJECT_UNAUTHORIZED"),
         "High", "TLS certificate verification disabled", "Do not disable certificate validation."),
    Rule("inner-html", JS, re.compile(r"\.innerHTML\s*=|dangerouslySetInnerHTML|document\.write\s*\("),
         "Medium", "Raw HTML injection sink (XSS risk)", "Use textContent or sanitise with a vetted library."),
    Rule("weak-hash", ANY, re.compile(r"(?i)\b(md5|sha1)\s*\(|hashlib\.(md5|sha1)\b|createHash\(\s*['\"](md5|sha1)"),
         "Low", "Weak hash algorithm (MD5/SHA1)",
         "Use SHA-256+ for integrity; bcrypt/argon2/scrypt for passwords.", 0.5),
    Rule("insecure-random", PY, re.compile(r"\brandom\.(random|randint|choice|randrange)\(.*(token|secret|password|key|otp)", re.I),
         "Medium", "Non-cryptographic RNG used for a secret", "Use the `secrets` module."),
    Rule("math-random-secret", JS, re.compile(r"Math\.random\(\).*(token|secret|password|key|otp)", re.I),
         "Medium", "Math.random used for a secret", "Use crypto.randomUUID / crypto.getRandomValues."),
    Rule("debug-true", ANY, re.compile(r"(?i)^\s*(DEBUG|FLASK_DEBUG)\s*[:=]\s*(True|1|['\"]true['\"])\s*$"),
         "Medium", "Debug mode enabled in committed config", "Drive debug flags from environment config."),
    Rule("cors-wildcard", ANY, re.compile(r"(?i)(Access-Control-Allow-Origin['\"]?\s*[:,]\s*['\"]\*|origins?\s*[:=]\s*['\"]\*['\"]|CORS_ALLOW_ALL_ORIGINS\s*=\s*True)"),
         "Medium", "CORS allows any origin", "Restrict allowed origins explicitly."),
    Rule("bind-all", ANY, re.compile(r"""(host\s*=\s*|['"])0\.0\.0\.0['"]"""), "Low",
         "Service binds to all interfaces", "Bind to localhost unless external exposure is intended.", 0.4),
    Rule("jwt-none", ANY, re.compile(r"""(?i)algorithms?\s*[:=]\s*\[?\s*['"]none['"]|verify_signature['"]?\s*:\s*False"""),
         "Critical", "JWT signature verification disabled", "Always verify JWT signatures with a fixed algorithm.", 0.8),
    Rule("log-secret", ANY, re.compile(r"(?i)(log(ger)?\.\w+|console\.log|print)\s*\(.*\b(password|secret|token|api_?key)\b"),
         "Medium", "Possible logging of sensitive data", "Never log credentials; redact sensitive fields.", 0.5),
    Rule("bare-except", PY, re.compile(r"^\s*except\s*:\s*(pass)?\s*$"), "Medium",
         "Bare `except:` swallows all errors (including KeyboardInterrupt)",
         "Catch specific exceptions and handle or re-raise them.", 0.95),
    Rule("empty-catch", JS, re.compile(r"catch\s*(\(\s*\w*\s*\))?\s*\{\s*\}"), "Medium",
         "Empty catch block swallows errors", "Handle, log, or rethrow the error.", 0.95),
]

CATEGORY: dict[str, Category] = {"bare-except": "correctness", "empty-catch": "correctness"}

# ---- request-input taint (lightweight, within the added lines of one file) ----
# An injection sink fed by request input is Critical regardless of what an LLM thinks: this must not
# depend on model variance (seen live: the same command injection rated Critical, then High).
INJECTION_RULES = {"sql-fstring", "sql-format", "sql-template", "shell-true", "os-system",
                   "child-process-exec", "eval", "new-function"}
SOURCE = {
    "js": re.compile(r"\b(req|request|ctx\.request)\.(query|params|body|headers|cookies)\b"),
    "py": re.compile(r"\brequest\.(args|form|json|values|GET|POST|query_params|path_params|data|files|cookies|headers)\b"),
}
SANITIZER = re.compile(r"(?i)\b(parseInt|parseFloat|Number|Boolean|int|float|bool|uuid\w*|encodeURIComponent|"
                       r"escape\w*|sanitiz\w*|validat\w*|quote|shlex\.quote|shellescape|zod|joi)\s*\(")
_JS_ASSIGN = re.compile(r"\b(?:const|let|var)\s+(\w+)\s*=\s*(.+)")
_JS_DESTRUCT = re.compile(r"\b(?:const|let|var)\s*\{([^}]*)\}\s*=\s*(.+)")
_PY_ASSIGN = re.compile(r"^\s*(\w+)\s*(?::\s*[\w\[\], ]+)?=\s*(.+)")


def tainted_names(lang: str | None, lines: list[tuple[int, str]]) -> set[str]:
    family = "py" if lang == "python" else "js" if lang in ("javascript", "typescript") else None
    if family is None:
        return set()
    src, names = SOURCE[family], set[str]()
    for _ in range(2):          # two passes: catches one level of re-assignment (b = a + "x")
        for _, text in lines:
            rhs_names: list[tuple[list[str], str]] = []
            if family == "js":
                if m := _JS_DESTRUCT.search(text):
                    rhs_names.append(([n.split(":")[-1].split("=")[0].strip() for n in m[1].split(",")], m[2]))
                elif m := _JS_ASSIGN.search(text):
                    rhs_names.append(([m[1]], m[2]))
            elif m := _PY_ASSIGN.match(text):
                rhs_names.append(([m[1]], m[2]))
            for targets, rhs in rhs_names:
                if SANITIZER.search(rhs):
                    continue
                if src.search(rhs) or any(re.search(rf"\b{re.escape(n)}\b", rhs) for n in names):
                    names.update(t for t in targets if t.isidentifier())
    return names


def _uses_request_input(lang: str | None, text: str, names: set[str]) -> bool:
    family = "py" if lang == "python" else "js"
    return bool(SOURCE[family].search(text)) or any(re.search(rf"\b{re.escape(n)}\b", text) for n in names)


def scan(path: str, lang: str | None, lines: list[tuple[int, str]]) -> list[Finding]:
    out: list[Finding] = []
    tainted = tainted_names(lang, lines)
    for no, text in lines:
        stripped = text.lstrip()
        if stripped.startswith(("#", "//", "*", "/*")):
            continue
        for r in RULES:
            if r.langs and lang not in r.langs:
                continue
            if r.rx.search(text):
                sev, conf, title, impact = r.sev, r.conf, r.title, ""
                if r.key in INJECTION_RULES and lang in ("python", "javascript", "typescript") \
                        and _uses_request_input(lang, text, tainted):
                    sev, conf = "Critical", 0.9
                    title = f"{r.title} — reachable from request input"
                    impact = "An HTTP caller controls this value, so this is directly exploitable."
                out.append(Finding(
                    cat=CATEGORY.get(r.key, "security"), sev=sev, rule=f"pattern/{r.key}",
                    path=path, line=no, title=title, evidence=text.strip()[:200],
                    impact=impact, fix=r.fix, conf=conf))
    return out
