"""`/ai-review` command parsing, permission policy, and proposal-comment body edits.

Pure functions only (no I/O) so the policy is easy to test exhaustively.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import state as hidden

PERMISSION_RANK = {"none": 0, "read": 1, "triage": 2, "write": 3, "maintain": 4, "admin": 5}
# minimum repository role per command; "author" = PR author may also run it
POLICY: dict[str, tuple[str, bool]] = {
    "publish": ("write", True),
    "dismiss": ("write", True),
    "explain": ("read", True),
    "rerun": ("write", True),
    "override": ("maintain", False),   # unblocking a Critical is never the author's call
    "help": ("none", True),
}
_CMD = re.compile(r"^\s*/ai-review\s+(\w+)(.*)$", re.I | re.M)
_FID = re.compile(r"^F\d{1,3}$", re.I)
MAX_REASON = 300


@dataclass
class Command:
    name: str
    ids: list[str]
    all: bool
    reason: str
    raw: str


class CommandError(ValueError):
    pass


def parse(body: str) -> Command | None:
    """First `/ai-review <cmd>` line in a comment, or None. Unknown commands raise."""
    m = _CMD.search(body or "")
    if not m:
        return None
    name, rest = m[1].lower(), m[2].strip()
    if name not in POLICY:
        raise CommandError(f"Unknown command `{name}`. Try `/ai-review help`.")
    tokens = rest.split()
    ids, i = [], 0
    while i < len(tokens) and (_FID.match(tokens[i].strip(",")) or tokens[i].lower() == "all"):
        ids.append(tokens[i].strip(",").upper())
        i += 1
    reason = " ".join(tokens[i:])[:MAX_REASON]
    cmd = Command(name=name, ids=[x for x in ids if x != "ALL"], all="ALL" in ids, reason=reason, raw=m[0].strip())
    if name in ("dismiss", "explain") and not cmd.ids:
        raise CommandError(f"`/ai-review {name}` needs a finding id, e.g. `/ai-review {name} F3`.")
    if name in ("dismiss", "override") and not cmd.reason:
        raise CommandError(f"`/ai-review {name}` needs a reason (it is recorded in the audit log).")
    return cmd


def allowed(cmd: str, role: str, is_author: bool) -> bool:
    need, author_ok = POLICY[cmd]
    return PERMISSION_RANK.get(role, 0) >= PERMISSION_RANK[need] or (author_ok and is_author)


# ---------- proposal body edits ----------
_BOX = re.compile(r"^- \[(?P<x>[ xX])\] \*\*(?P<id>F\d+)\*\*", re.M)


def ticked(body: str) -> list[str]:
    return [m["id"] for m in _BOX.finditer(body or "") if m["x"].lower() == "x"]


def with_state(body: str, st: dict) -> str:
    new = hidden.encode(st)
    return hidden._RX.sub(lambda _m: new, body, count=1) if hidden._RX.search(body) else f"{new}\n{body}"


def mark(body: str, fid: str, note: str, strike: bool = False) -> str:
    """Annotate one finding line (idempotent per note)."""
    def repl(m: re.Match) -> str:
        line = m[0]
        if note in line:
            return line
        if strike:
            head, _, rest = line.partition(f"**{fid}**")
            line = f"{head}**{fid}** ~~{rest.strip()}~~"
        return f"{line} — {note}"
    return re.sub(rf"^- \[[ xX]\] \*\*{re.escape(fid)}\*\*.*$", repl, body, count=1, flags=re.M)


AUDIT_HEADER = "<details><summary>Activity</summary>\n\n"


def audit(body: str, line: str) -> str:
    """Append to the Activity log (created before the footer on first use)."""
    entry = f"- {line}\n"
    if AUDIT_HEADER in body:
        start = body.index(AUDIT_HEADER) + len(AUDIT_HEADER)
        end = body.index("</details>", start)
        return body[:end] + entry + body[end:]
    block = f"{AUDIT_HEADER}{entry}\n</details>\n\n"
    idx = body.rfind("<sub>")
    return body[:idx] + block + body[idx:] if idx != -1 else body + "\n" + block


HELP = """**AI review commands** (comment on the PR):
- `/ai-review publish` — post the findings ticked in the proposal as inline review comments
  (`publish all`, or `publish F1 F3`)
- `/ai-review dismiss F3 <reason>` — hide a finding; it won't be raised again on this PR
- `/ai-review explain F3` — explain a finding in more detail
- `/ai-review rerun` — review the latest commit again
- `/ai-review override <reason>` — maintainers only: unblock the merge gate"""
