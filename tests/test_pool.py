import asyncio

import pytest
from google.adk.models.llm_request import LlmRequest
from google.genai import types

from latest_ai_development.models.pool import (
    AllModelsFailed,
    BudgetExceeded,
    ModelPool,
    PooledLlm,
    ProviderSpec,
    ResponseCache,
    classify_error,
    response_text,
)

from .fake_llm import AuthenticationError, RateLimitError, factory

SPEC = {"gemini": ProviderSpec(("gemini/m",), rpm=60, timeout=5, max_tokens=100),
        "groq": ProviderSpec(("groq/a", "groq/b"), rpm=60, timeout=5, max_tokens=100)}
ENV = {"GEMINI_KEY_1": "g1", "GEMINI_KEY_2": "g2", "GROQ_KEY_1": "q1", "GROQ_KEY_2": "q2",
       "UNRELATED": "x", "GEMINI_KEY_3": ""}


class Clock:
    def __init__(self):
        self.t = 1000.0
        self.slept: list[float] = []

    def __call__(self):
        return self.t

    async def sleep(self, s):
        self.slept.append(s)
        self.t += s


def req(text="hi", system="sys"):
    return LlmRequest(contents=[types.Content(role="user", parts=[types.Part(text=text)])],
                      config=types.GenerateContentConfig(system_instruction=system))


def pool(script, log=None, budget=10_000, clock=None, cache=None):
    clock = clock or Clock()
    log = [] if log is None else log
    p = ModelPool.from_env(ENV, providers=SPEC, inner_factory=factory(script, log),
                           clock=clock, sleep=clock.sleep)
    p.budget = budget
    if cache:
        p.cache = cache
    return p, log, clock


def test_slots_from_env_skip_empty_keys():
    p, _, _ = pool(lambda *a: "ok")
    assert sorted(s.name for s in p.slots) == ["gemini#1:m", "gemini#2:m", "groq#1:a", "groq#1:b", "groq#2:a", "groq#2:b"]


def test_routing_prefers_provider_and_spreads_keys_across_roles():
    p, _, _ = pool(lambda *a: "ok")
    c = p.candidates("correctness")
    assert c[0].provider == "gemini" and c[-1].provider == "groq"
    # preferred models of every key come before fallback models
    groq = [s.model for s in c if s.provider == "groq"]
    assert groq == ["groq/a", "groq/a", "groq/b", "groq/b"]
    firsts = {r: p.candidates(r)[0].name for r in ("correctness", "security", "maintainability", "test_gap")}
    assert firsts["correctness"] != firsts["security"]            # parallel Gemini reviewers
    assert firsts["maintainability"] != firsts["test_gap"]        # parallel Groq reviewers


async def test_failover_on_rate_limit_then_cooldown_skips_slot():
    calls = []

    def script(role, r, model):
        calls.append(model)
        return RateLimitError("429") if "gemini" in model else "ok-groq"

    p, _, clock = pool(script)
    resp = await p.generate("correctness", req())
    assert response_text(resp) == "ok-groq"
    assert calls[:2] == ["gemini/m|g1", "gemini/m|g2"]           # both gemini keys tried first
    assert all(s.cooldown_until > clock() for s in p.slots if s.provider == "gemini")
    calls.clear()
    await p.generate("security", req("other"))
    assert not any("gemini" in c for c in calls)                 # cooled-down keys not retried
    clock.t += 31                                                # RateLimitError.retry_after = 30
    calls.clear()
    await p.generate("security", req("third"))
    assert "gemini" in calls[0]                                  # back after retry_after


async def test_auth_error_disables_slot_for_run():
    p, _, _ = pool(lambda role, r, m: AuthenticationError("401") if "gemini" in m else "ok")
    assert response_text(await p.generate("verify", req())) == "ok"
    gem = [s for s in p.slots if s.provider == "gemini"]
    assert all(s.disabled == "fatal" for s in gem)
    assert all(not s.available(10**9) for s in gem)              # never comes back this run


async def test_all_failed_raises_and_pooled_llm_returns_error_json():
    p, _, _ = pool(lambda *a: RateLimitError("429"))
    with pytest.raises(AllModelsFailed):
        await p.generate("triage", req())
    p2, _, _ = pool(lambda *a: RateLimitError("429"))
    out = [r async for r in PooledLlm(p2, "triage").generate_content_async(req())]
    assert '"error": "unavailable"' in response_text(out[0])


async def test_empty_response_fails_over():
    p, _, _ = pool(lambda role, r, m: "" if "gemini" in m else "fallback")
    assert response_text(await p.generate("verify", req())) == "fallback"


async def test_timeout_fails_over(monkeypatch):
    async def slow_script(*a):
        await asyncio.sleep(10)

    def script(role, r, m):
        return TimeoutError() if "gemini" in m else "ok"

    p, _, _ = pool(script)
    assert response_text(await p.generate("security", req())) == "ok"
    gem = [s for s in p.slots if s.provider == "gemini"]
    assert sum(s.cooldown_until > 0 for s in gem) == 1      # only the slot actually tried is cooled


async def test_budget_enforced_and_usage_accounted():
    p, _, _ = pool(lambda *a: "x" * 400, budget=150)
    await p.generate("triage", req(system="s" * 400))
    assert p.usage.total >= 150 and p.usage.by_role["triage"]["calls"] == 1
    with pytest.raises(BudgetExceeded):
        await p.generate("triage", req("again"))


async def test_pacing_respects_rpm_per_slot():
    p, _, clock = pool(lambda *a: "ok")
    for s in p.slots:
        s.spec = ProviderSpec(s.spec.models, rpm=6, timeout=5, max_tokens=10)   # 10s interval
    await p.generate("verify", req("a"))
    await p.generate("verify", req("b"))
    assert clock.slept and abs(clock.slept[-1] - 10) < 0.01


async def test_cache_hit_costs_no_call(tmp_path):
    log: list = []
    p, log, _ = pool(lambda *a: "cached!", log=log, cache=ResponseCache(str(tmp_path)))
    await p.generate("triage", req())
    p2, log2, _ = pool(lambda *a: "different", cache=ResponseCache(str(tmp_path)))
    assert response_text(await p2.generate("triage", req())) == "cached!"
    assert log2 == [] and p2.usage.cache_hits == 1
    # different prompt -> miss
    assert response_text(await p2.generate("triage", req("changed"))) == "different"


async def test_request_model_is_rewritten_to_slot_model():
    """Regression: ADK sets request.model='pool/<role>'; LiteLlm would send that to the provider."""
    p, log, _ = pool(lambda *a: "ok")
    r = req()
    r.model = "pool/correctness"
    assert response_text(await p.generate("correctness", r)) == "ok"
    assert r.model == "pool/correctness"            # caller's request not mutated


async def test_bad_request_stops_after_two_attempts():
    BadRequest = type("BadRequestError", (Exception,), {})
    calls = []

    def script(role, r, m):
        calls.append(m)
        return BadRequest("invalid")

    p, _, _ = pool(script)
    with pytest.raises(AllModelsFailed):
        await p.generate("correctness", req())
    assert len(calls) == 2                           # not 6 slots' worth of wasted calls


async def test_timeout_skips_other_keys_of_same_provider():
    """Seen in Actions: Gemini timed out on key 2, then again on key 3 (+100s each) before Groq."""
    calls = []

    def script(role, r, m):
        calls.append(m)
        return TimeoutError() if "gemini" in m else "ok-from-groq"

    p, _, _ = pool(script)
    assert response_text(await p.generate("security", req())) == "ok-from-groq"
    assert sum("gemini" in c for c in calls) == 1           # one slow attempt, not one per key


@pytest.mark.parametrize("exc,kind", [
    (RateLimitError("x"), "rate_limited"), (AuthenticationError("x"), "fatal"),
    (TimeoutError(), "timeout"), (RuntimeError("boom"), "transient"),
    (type("BadRequestError", (Exception,), {})("x"), "bad_request"),
])
def test_classify_error(exc, kind):
    assert classify_error(exc)[0] == kind
