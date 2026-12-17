"""Secret detection on added lines. Evidence is always masked: the bot must never repost a
leaked credential into a PR comment."""

from __future__ import annotations

import math
import re
from collections import Counter

from ..schemas import Finding
from .filters import is_test_file

# (rule, regex, title). Provider patterns are high-precision.
PROVIDER_PATTERNS = [
    ("aws-access-key", re.compile(r"\b(AKIA|ASIA)[0-9A-Z]{16}\b"), "AWS access key"),
    ("github-token", re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{36,}\b|\bgithub_pat_[A-Za-z0-9_]{60,}\b"), "GitHub token"),
    ("google-api-key", re.compile(r"\bAIza[0-9A-Za-z_\-]{35}\b"), "Google API key"),
    ("groq-api-key", re.compile(r"\bgsk_[A-Za-z0-9]{40,}\b"), "Groq API key"),
    ("openai-api-key", re.compile(r"\bsk-(proj-)?[A-Za-z0-9_\-]{32,}\b"), "OpenAI-style API key"),
    ("slack-token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "Slack token"),
    ("stripe-live-key", re.compile(r"\b[sr]k_live_[A-Za-z0-9]{20,}\b"), "Stripe live key"),
    ("private-key", re.compile(r"-----BEGIN (RSA |EC |DSA |OPENSSH |PGP )?PRIVATE KEY( BLOCK)?-----"), "Private key"),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), "JSON Web Token"),
    ("db-url-credentials", re.compile(r"\b[a-z][a-z0-9+]*://[^\s:/@]+:[^\s@/]{3,}@[^\s/]+"), "Credentials in connection URL"),
]

GENERIC = re.compile(
    r"""(?ix)\b([a-z0-9_\-.]*(password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|
    client[_-]?secret|auth)[a-z0-9_\-.]*)\b["']?\s*[:=]\s*["']([^"'\s]{8,})["']""")
PLACEHOLDER = re.compile(
    r"(?i)(example|sample|dummy|changeme|change_me|your[_-]|xxx|\*\*\*|<[^>]+>|\$\{|\{\{|%s|"
    r"placeholder|redacted|test|fake|none|null|todo|password123?)")


def entropy(s: str) -> float:
    counts = Counter(s)
    return -sum(c / len(s) * math.log2(c / len(s)) for c in counts.values())


def mask(s: str) -> str:
    return s if len(s) <= 8 else f"{s[:4]}…{s[-2:]}"


def secret_values(lines: list[tuple[int, str]]) -> list[str]:
    """Raw secret strings on these lines (for redaction elsewhere; never stored or rendered)."""
    out = []
    for _, text in lines:
        for _, rx, _ in PROVIDER_PATTERNS:
            out += [m[0] for m in rx.finditer(text)]
        for m in GENERIC.finditer(text):
            if not PLACEHOLDER.search(m[3]) and entropy(m[3]) >= 3.0:
                out.append(m[3])
    return [v for v in out if len(v) >= 8]


def redact(text: str | None, values: list[str]) -> str | None:
    """Mask known secret values and anything matching a provider pattern. Applied to all
    finding text (LLM output can quote secrets verbatim) before anything is rendered."""
    if not text:
        return text
    for v in sorted(set(values), key=len, reverse=True):
        text = text.replace(v, mask(v))
    for _, rx, _ in PROVIDER_PATTERNS:
        text = rx.sub(lambda m: mask(m[0]), text)
    return text


def scan(path: str, lines: list[tuple[int, str]]) -> list[Finding]:
    in_test = is_test_file(path)
    findings: list[Finding] = []
    for no, text in lines:
        hit = False
        for rule, rx, title in PROVIDER_PATTERNS:
            if m := rx.search(text):
                hit = True
                findings.append(Finding(
                    cat="security", sev="High" if in_test and rule != "private-key" else "Critical",
                    rule=f"secret/{rule}", path=path, line=no, title=f"Hard-coded {title}",
                    evidence=text.replace(m[0], mask(m[0])).strip()[:200],
                    impact="Anyone with repository read access (and its history) can use this credential.",
                    fix="Remove it, rotate the credential immediately, and load it from a secret store "
                        "or environment variable. Rewriting history does not un-leak a pushed secret.",
                    conf=0.95))
                break
        if hit:
            continue
        if (m := GENERIC.search(text)) and not PLACEHOLDER.search(m[3]) and entropy(m[3]) >= 3.0:
            findings.append(Finding(
                cat="security", sev="Medium" if in_test else "High", rule="secret/generic",
                path=path, line=no, title=f"Possible hard-coded secret in `{m[1]}`",
                evidence=text.replace(m[3], mask(m[3])).strip()[:200],
                impact="Credentials in source control are exposed to everyone with repo access.",
                fix="Read the value from configuration/secret storage (e.g. environment variable).",
                conf=0.7))
    return findings
