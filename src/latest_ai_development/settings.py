"""Runtime settings and secret bootstrap (template contract).

Environment variables follow the company template: `PORT`, `API_HOST`, `API_ROOT_PATH`, `CONTEXT`,
`LOG_LEVEL`, `CLOUD_PROVIDER`, `AWS_REGION`, `AZURE_KEY_VAULT_URL`, `OUTPUT_DIR`, `REPORT_OUTPUT_FILE`.

Secrets: any `<NAME>_SECRET` variable holds a secret *name*, resolved through the configured secret
manager into `<NAME>` (e.g. `GITHUB_TOKEN_SECRET` -> `GITHUB_TOKEN`, `GEMINI_KEY_1_SECRET` ->
`GEMINI_KEY_1`). With `CLOUD_PROVIDER` unset the value is used as-is (local development), and plain
`<NAME>` variables keep working, so an existing `.env` needs no change.
"""

from __future__ import annotations

import logging
import os
from collections.abc import MutableMapping
from functools import lru_cache
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SECRET_SUFFIX = "_SECRET"
# template provider names -> the first key slot of our key pool
SECRET_ALIASES = {"GEMINIAI_API_KEY": "GEMINI_KEY_1", "GROQ_API_KEY": "GROQ_KEY_1"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    app_name: str = "latest-ai-development"
    app_env: str = "dev"
    api_host: str = "0.0.0.0"   # noqa: S104 — container contract
    port: int = 8080
    api_root_path: str = ""
    debug: bool = False
    log_level: str = "INFO"
    context: str = ""
    cloud_provider: str = ""
    aws_region: str = "us-east-1"
    azure_key_vault_url: str = ""
    output_dir: str = ""
    report_output_file: str = "report.md"
    provider: str = ""          # "LITELLM" routes every agent through the company AI gateway

    @property
    def normalized_api_root_path(self) -> str:
        path = self.api_root_path.strip().rstrip("/")
        return "" if not path else (path if path.startswith("/") else f"/{path}")


@lru_cache
def get_settings() -> Settings:
    return Settings()


def load_env_file() -> None:
    """Local runs read `<project>/.env`. Tests opt out (AI_REVIEW_NO_DOTENV) so real keys never leak in."""
    if os.environ.get("AI_REVIEW_NO_DOTENV"):
        return
    from dotenv import load_dotenv
    load_dotenv(PROJECT_ROOT / ".env", override=False)


def resolve_secrets(env: MutableMapping[str, str] | None = None, manager=None) -> list[str]:
    """Resolve `<NAME>_SECRET` vars into `<NAME>` (never overwrites an explicit `<NAME>`).
    Returns the names resolved (never values). Fails loudly: a missing secret is a deploy error."""
    target_env: MutableMapping[str, str] = os.environ if env is None else env
    wanted = {k[: -len(SECRET_SUFFIX)]: v for k, v in target_env.items() if k.endswith(SECRET_SUFFIX) and v}
    if not wanted:
        return []
    if manager is None:
        from .secrets_manager import SecretsManager
        manager = SecretsManager()
    resolved = []
    for name, secret_name in sorted(wanted.items()):
        target = SECRET_ALIASES.get(name, name)
        if target_env.get(target):
            continue
        value = manager.get_secret(secret_name)
        if value:
            target_env[target] = value
            resolved.append(target)
    if resolved:
        log.info("resolved secrets: %s", ", ".join(resolved))
    return resolved


_bootstrapped = False


def bootstrap() -> Settings:
    """Idempotent: .env -> secrets -> settings. Call before building the model pool."""
    global _bootstrapped
    if not _bootstrapped:
        load_env_file()
        resolve_secrets()
        get_settings.cache_clear()
        _bootstrapped = True
    return get_settings()
