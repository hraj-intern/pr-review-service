"""Risk tags per file: drive reviewer triage (e.g. Security only runs on tagged chunks)."""

from __future__ import annotations

import re

PATH_TAGS = [
    ("auth", re.compile(r"(?i)(auth|login|session|token|oauth|jwt|permission|rbac|acl|password)")),
    ("crypto", re.compile(r"(?i)(crypt|cipher|hash|sign|cert|tls|ssl|key)")),
    ("data", re.compile(r"(?i)(model|schema|migration|repository|dao|db|sql|query)")),
    ("api", re.compile(r"(?i)(route|controller|handler|endpoint|api|view|resolver|graphql)")),
    ("config", re.compile(r"(?i)(config|settings|\.env|docker|compose|helm|k8s|terraform|\.tf$|\.ya?ml$|nginx)")),
    ("ci", re.compile(r"(?i)(\.github/workflows|\.gitlab-ci|jenkinsfile|azure-pipelines|\.circleci)")),
    ("deps", re.compile(r"(?i)(requirements.*\.txt|pyproject\.toml|package\.json|pom\.xml|build\.gradle|go\.mod|Gemfile|Cargo\.toml)$")),
]
CONTENT_TAGS = [
    ("data", re.compile(r"(?i)\b(select|insert|update|delete)\b.+\b(from|into|set|where)\b|cursor\.|\.execute\(|\bquery\(")),
    ("io", re.compile(r"(?i)\b(open\(|subprocess|os\.system|child_process|fs\.(write|read)|requests\.|fetch\(|axios|http\.)")),
    ("auth", re.compile(r"(?i)\b(password|authorize|authenticate|is_admin|permission|role|jwt|bearer)\b")),
    ("crypto", re.compile(r"(?i)\b(hashlib|bcrypt|crypto\.|cipher|hmac|secrets\.)")),
    ("deserialize", re.compile(r"(?i)\b(pickle|yaml\.load|marshal|eval\(|exec\(|JSON\.parse)")),
]
SECURITY_TAGS = {"auth", "crypto", "data", "api", "config", "ci", "io", "deserialize", "deps"}


def tag(path: str, added: list[str]) -> list[str]:
    tags = {t for t, rx in PATH_TAGS if rx.search(path)}
    text = "\n".join(added)
    tags |= {t for t, rx in CONTENT_TAGS if rx.search(text)}
    return sorted(tags)
