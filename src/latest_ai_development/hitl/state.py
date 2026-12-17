"""Hidden review state embedded in the bot's proposal comment.

The state is base64-encoded JSON inside an HTML comment, so PR content can't break out of it
with `-->`. It is ONLY trusted when the comment author is the bot: anyone can post a comment
containing the marker, and a forged state could otherwise "publish" arbitrary findings or
suppress real ones.
"""

from __future__ import annotations

import base64
import json
import os
import re
from typing import Any

MARKER = "ai-review:state"
_RX = re.compile(r"<!--\s*" + re.escape(MARKER) + r"\s+([A-Za-z0-9+/=]+)\s*-->")
STATE_VERSION = 1


def bot_login() -> str:
    return os.environ.get("AI_REVIEW_BOT_LOGIN", "github-actions[bot]")


def encode(state: dict[str, Any]) -> str:
    payload = base64.b64encode(json.dumps({"v": STATE_VERSION, **state}, separators=(",", ":")).encode())
    return f"<!-- {MARKER} {payload.decode()} -->"


def decode(body: str) -> dict[str, Any] | None:
    m = _RX.search(body or "")
    if not m:
        return None
    try:
        data = json.loads(base64.b64decode(m[1], validate=True))
    except (ValueError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) and data.get("v") == STATE_VERSION else None


def find_bot_state(comments: list[dict]) -> tuple[int | None, dict[str, Any] | None]:
    """Latest trusted state comment -> (comment_id, state)."""
    login = bot_login()
    for c in reversed(comments):
        if c.get("author") != login:
            continue
        if (st := decode(c.get("body", ""))) is not None:
            return c.get("id"), st
    return None, None
