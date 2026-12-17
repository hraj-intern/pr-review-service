"""Minimal GitHub REST calls for things the MCP server (v2.3.0) does not expose:
commit statuses, artifact zip bytes, and collaborator permission level.
"""

from __future__ import annotations

import asyncio
import io
import os
import zipfile

import httpx

API = os.environ.get("GITHUB_API_URL", "https://api.github.com")
MAX_ARTIFACT_BYTES = 50 * 1024 * 1024
RETRY_DELAYS = (2.0, 5.0)


class GitHubRest:
    def __init__(self, token: str | None = None, *, client: httpx.AsyncClient | None = None):
        token = token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
        self._client = client or httpx.AsyncClient(
            base_url=API,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"},
            timeout=30.0, follow_redirects=True,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _send(self, method: str, url: str, **kw) -> httpx.Response:
        """All calls here are idempotent (status set, reads), so 5xx/429 are retried."""
        for delay in (*RETRY_DELAYS, None):
            try:
                r = await self._client.request(method, url, **kw)
            except httpx.TransportError:
                if delay is None:
                    raise
            else:
                if r.status_code not in (429, 500, 502, 503, 504) or delay is None:
                    return r
            await asyncio.sleep(0 if os.environ.get("AI_REVIEW_NO_BACKOFF") else delay)
        raise AssertionError("unreachable")

    async def set_status(self, owner: str, repo: str, sha: str, state: str,
                         description: str, context: str = "ai-review/gate",
                         target_url: str | None = None) -> None:
        payload = {"state": state, "description": description[:140], "context": context}
        if target_url:
            payload["target_url"] = target_url
        r = await self._send("POST", f"/repos/{owner}/{repo}/statuses/{sha}", json=payload)
        r.raise_for_status()

    async def status_contexts(self, owner: str, repo: str, ref: str) -> list[str]:
        """Contexts of commit statuses on `ref` (no MCP tool reads statuses for an arbitrary commit)."""
        r = await self._send("GET", f"/repos/{owner}/{repo}/commits/{ref}/status")
        if r.status_code in (403, 404, 422):
            return []
        r.raise_for_status()
        return [s.get("context", "") for s in r.json().get("statuses", [])]

    async def permission(self, owner: str, repo: str, user: str) -> str:
        """Returns admin | maintain | write | triage | read | none."""
        r = await self._send("GET", f"/repos/{owner}/{repo}/collaborators/{user}/permission")
        if r.status_code == 404:
            return "none"
        r.raise_for_status()
        data = r.json()
        return data.get("role_name") or data.get("permission") or "none"

    async def artifact_files(self, owner: str, repo: str, artifact_id: int,
                             name_filter=lambda n: True) -> dict[str, bytes]:
        """Download an artifact zip and return {member_name: bytes} for matching members."""
        r = await self._send("GET", f"/repos/{owner}/{repo}/actions/artifacts/{artifact_id}/zip")
        r.raise_for_status()
        if len(r.content) > MAX_ARTIFACT_BYTES:
            return {}
        out: dict[str, bytes] = {}
        with zipfile.ZipFile(io.BytesIO(r.content)) as zf:
            for info in zf.infolist():
                if not info.is_dir() and info.file_size <= MAX_ARTIFACT_BYTES and name_filter(info.filename):
                    out[info.filename] = zf.read(info)
        return out
