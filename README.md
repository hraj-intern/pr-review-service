# PR Review Agent (service)

Multi-agent pull-request reviewer built with **Google ADK** and the **GitHub MCP server**, packaged
to the company LangChain/LangGraph template contract (FastAPI + Docker + Jenkins + Helm).

Give it a PR URL or ID. It reads the PR through GitHub MCP, runs zero-token code analysis
(secrets, injection patterns with request-input taint, ruff/Biome, duplication, CI + coverage),
then specialist AI reviewers (correctness, security, maintainability, tests/CI) and a verifier,
and returns a consolidated report: summary, affected components, findings by category with
severity/impact/fix, quality score and merge readiness. Only verified **Critical** issues block.

## Run

| Way | Command |
|---|---|
| HTTP service | `uv run latest_ai_development` (or `python -m latest_ai_development.main`; Docker CMD) |
| One review, CLI | `uv run test https://github.com/o/r/pull/1` |
| JSON trigger | `uv run run_with_trigger '{"pr": "o/r#1", "mode": "draft"}'` |
| Chat UI with agent trace | `uv run adk web src` → pick `latest_ai_development`, send a PR URL |
| GitHub Action | `uses: hraj-intern/pr-review-service@v0.2.0` (see `examples/workflows/`) |

## API

- `GET /health` — liveness.
- `GET /ready` — 200 when a GitHub token and the MCP server are available; reports the LLM provider and key count.
- `POST /ask` — `{"pr": "<URL | owner/repo#12 | 12>", "mode": "draft" | "auto", "post": false, "force": false}`
  - **draft** (default): report only, nothing written to GitHub. `"post": true` also posts the
    proposal comment + `ai-review/gate` status; findings stay unpublished until a human publishes them.
  - **auto**: posts the proposal and publishes High/Critical findings as inline review comments.
  - Response: `thread_id`, `status`, `score`, `verdict`, `gate`, `blocking`, `findings[]`, `report_md`, `usage` (tokens, estimated cost).
- `POST /resume` — `{"thread_id": "o/r#12", "value": "/ai-review publish F1", "context": {"user": "alice"}}`.
  Human-in-the-loop decision, same commands as PR comments (`publish|dismiss|explain|rerun|override|help`).
  **Off by default** (`AI_REVIEW_API_COMMANDS=true`): the API can't verify the caller, so only enable it behind platform auth.

## Configuration

- `src/latest_ai_development/config/agents.yaml` — agent prompts (shared rubric / untrusted-input / output contract).
- `src/latest_ai_development/config/models.yaml` — providers, per-agent routing, key rotation.
  Default: free-tier key pool (`GEMINI_KEY_n`, `GROQ_KEY_n`). `PROVIDER=LITELLM`: the company AI gateway
  (key from the secret named by `LITELLM_API_KEY_SECRET`; generation settings are gateway-managed).
- Secrets: any `<NAME>_SECRET` env var is a secret **name** resolved via `CLOUD_PROVIDER` (`AWS` | `AZURE`)
  into `<NAME>`; with `CLOUD_PROVIDER` empty the value is used as-is. See `.env.example`.
- Per repository: `.github/ai-review.yml` (mode, ignore globs, limits such as `ci_wait_seconds`).
- `OUTPUT_DIR` / `REPORT_OUTPUT_FILE`: where the markdown report is written.

## Develop

```bash
uv sync --all-extras
uv run pytest -q            # also writes coverage.xml + testreport.xml (Sonar in Jenkinsfile.ci)
uv run ruff check src tests
uv run mypy src
uv run python -m compileall -q src tests
```

`Jenkinsfile*` and `helm_chart/` are copied unchanged from the template (DevOps-owned).
