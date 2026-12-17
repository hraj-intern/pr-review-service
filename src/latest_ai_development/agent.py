"""ADK entry point. `adk web` / `adk run latest_ai_development` discover `root_agent` here.

Pipeline (SequentialAgent):
  ingest → ci → preanalysis                     (code only, 0 tokens)
  → triage → triage_parse                        (1 small LLM call)
  → review_fanout[correctness|security|maintainability|test_gap]  (ParallelAgent; skipped when not needed)
  → review_parse → verifier → verify_apply       (verify only High/Critical LLM findings)
  → consolidate → usage → render                 (code only)
LLM stages are included only when model keys are configured (or AI_REVIEW_LLM != "0").
"""

from __future__ import annotations

import os

from google.adk.agents import BaseAgent, SequentialAgent

from .models.pool import ModelPool
from .reviewers.agents import llm_agent, review_fanout, verify_agent
from .stages.ci_stage import CIStage
from .stages.consolidate import ConsolidateStage
from .stages.ingest import IngestStage
from .stages.llm_stages import ReviewParseStage, TriageParseStage, UsageStage, VerifyApplyStage
from .stages.post import PostStage
from .stages.preanalysis import PreAnalysisStage
from .stages.render import RenderStage


def _pool_from_settings() -> ModelPool:
    """adk web / adk run import this module directly: load .env and resolve *_SECRET names first."""
    from .settings import bootstrap
    bootstrap()
    return ModelPool.from_env()


def build_pipeline(pool: ModelPool | None = None, *, llm: bool | None = None) -> SequentialAgent:
    if pool is None:
        pool = ModelPool.from_env()
    if llm is None:
        llm = os.environ.get("AI_REVIEW_LLM", "1") != "0" and bool(pool.slots)

    stages: list[BaseAgent] = [
        IngestStage(name="ingest", description="Gate + fetch PR via GitHub MCP"),
        CIStage(name="ci", description="CI status, coverage artifact, failed log tails"),
        PreAnalysisStage(name="preanalysis", description="Zero-token deterministic analysis"),
    ]
    if llm:
        stages += [
            llm_agent(pool, "triage"),
            TriageParseStage(name="triage_parse", description="Validate triage output"),
            review_fanout(pool),
            ReviewParseStage(name="review_parse", description="Validate reviewer findings against the diff"),
            verify_agent(pool),
            VerifyApplyStage(name="verify_apply", description="Apply verification verdicts"),
        ]
    stages += [
        ConsolidateStage(name="consolidate", description="Dedupe, score, merge readiness"),
        UsageStage(name="usage", description="Record LLM usage", pool=pool if llm else None),
        RenderStage(name="render", description="Render proposal comment"),
        PostStage(name="post", description="Post proposal + merge gate (opt-in)"),
    ]
    return SequentialAgent(
        name="review_pipeline",
        description="Reviews a GitHub pull request and proposes findings for human approval.",
        sub_agents=stages,
    )


root_agent = build_pipeline(_pool_from_settings())
