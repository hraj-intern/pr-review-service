"""Parse a PR reference from a URL, `owner/repo#N`, or a bare number + default repo."""

from __future__ import annotations

import re

from ..schemas import PRRef

_URL = re.compile(r"github\.com/([\w.-]+)/([\w.-]+)/pull/(\d+)", re.I)
_SHORT = re.compile(r"^([\w.-]+)/([\w.-]+)#(\d+)$")
_NUM = re.compile(r"^#?(\d+)$")


class PRRefError(ValueError):
    pass


def parse_pr_ref(text: str, default_repo: str | None = None) -> PRRef:
    """`default_repo` ("owner/repo") is used for bare numbers, e.g. GITHUB_REPOSITORY in CI."""
    text = (text or "").strip()
    if m := _URL.search(text):
        return PRRef(owner=m[1], repo=m[2], number=int(m[3]))
    # search tokens so "review owner/repo#12 please" works from chat
    for token in text.split():
        token = token.strip(".,;:()[]<>'\"")
        if m := _SHORT.match(token):
            return PRRef(owner=m[1], repo=m[2], number=int(m[3]))
    for token in text.split():
        if (m := _NUM.match(token.strip(".,;:"))) and default_repo and "/" in default_repo:
            owner, repo = default_repo.split("/", 1)
            return PRRef(owner=owner, repo=repo, number=int(m[1]))
    raise PRRefError(
        f"Could not find a PR reference in {text!r}. "
        "Use a URL (https://github.com/o/r/pull/1), 'owner/repo#1', or a number with a default repo."
    )
