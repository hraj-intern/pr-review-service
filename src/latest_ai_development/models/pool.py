"""Key pool + ADK model adapter.

* One `Slot` per (provider, key, model). Each reviewer role prefers a different key so parallel
  reviewers spread load; on 429/timeout/5xx the call fails over to the next healthy slot.
* Per-slot pacing (min interval from RPM) keeps free-tier keys under their limits.
* Run-level token budget: once spent, calls are refused (fail open, never crash).
* `PooledLlm` is a real ADK `BaseLlm`, so reviewers are standard `LlmAgent`s. It never raises:
  on total failure it yields a JSON error payload that the parse stage reports as
  "reviewer unavailable" — one failing reviewer must not take down a ParallelAgent run.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.genai import types
from pydantic import ConfigDict, PrivateAttr

log = logging.getLogger(__name__)

PROMPT_VERSION = "v3"   # bump when prompts change -> invalidates the response cache
MAX_BAD_REQUESTS = 2    # per role and call: a malformed request fails identically on every key


@dataclass(frozen=True)
class ProviderSpec:
    models: tuple[str, ...]            # litellm model ids, first = preferred
    rpm: int                           # requests/minute per key (configurable; free tiers vary)
    timeout: float
    max_tokens: int                    # includes reasoning tokens for thinking models; 0 = don't send
    extra: dict = field(default_factory=dict)
    key_prefix: str = ""               # env prefix of this provider's keys, e.g. GEMINI_KEY_
    api_base: str | None = None        # set for the AI gateway (OpenAI-compatible endpoint)


MODELS_YAML = Path(__file__).resolve().parents[1] / "config" / "models.yaml"


def _int_env(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def load_models_config(path: Path = MODELS_YAML) -> dict:
    import yaml
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


_CFG = load_models_config()


def gateway_mode(env: Mapping[str, str] | None = None) -> bool:
    src = os.environ if env is None else env
    return (src.get("PROVIDER") or _CFG.get("default_provider", "pool")).strip().upper() == "LITELLM"


def default_providers(env: Mapping[str, str] | None = None) -> dict[str, ProviderSpec]:
    """Providers from models.yaml. Pool mode = free-tier key pool; gateway mode = LiteLLM only."""
    gw = gateway_mode(env)
    out = {}
    for name, p in (_CFG.get("providers") or {}).items():
        if (name == "litellm") != gw:
            continue
        if name == "litellm":   # gateway-managed generation settings: forward nothing but the alias
            out[name] = ProviderSpec(tuple(f"openai/{m}" for m in p["models"]), rpm=int(p.get("rpm", 60)),
                                     timeout=float(p.get("timeout", 120)), max_tokens=0,
                                     api_base=(base := p["api_base"].rstrip("/") + "/v1"),
                                     extra={"api_base": base})
            continue
        out[name] = ProviderSpec(tuple(p["models"]), rpm=_int_env(f"AI_REVIEW_{name.upper()}_RPM", int(p["rpm"])),
                                 timeout=float(p["timeout"]), max_tokens=int(p["max_tokens"]),
                                 extra=dict(p.get("extra") or {}),
                                 key_prefix=p.get("key_prefix") or f"{name.upper()}_KEY_")
    return out


# agent -> provider preference and key-rotation start (see config/models.yaml)
ROUTING: dict[str, tuple[str, ...]] = {k: tuple(v) for k, v in (_CFG.get("routing") or {}).items()}
ROLE_OFFSET: dict[str, int] = dict(_CFG.get("role_offset") or {})


class BudgetExceeded(RuntimeError):
    pass


class AllModelsFailed(RuntimeError):
    pass


@dataclass
class Slot:
    provider: str
    index: int
    key: str = field(repr=False)
    model: str
    spec: ProviderSpec
    cooldown_until: float = 0.0
    disabled: str | None = None
    last_call: float = 0.0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)
    calls: int = 0
    failures: int = 0

    @property
    def name(self) -> str:
        return f"{self.provider}#{self.index}:{self.model.split('/')[-1]}"

    def available(self, now: float) -> bool:
        return self.disabled is None and now >= self.cooldown_until


@dataclass
class Usage:
    calls: int = 0
    cache_hits: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0
    priced: bool = True              # False if any call used a model with no known price
    failures: list[str] = field(default_factory=list)
    by_role: dict[str, dict] = field(default_factory=dict)
    calls_log: list[dict] = field(default_factory=list)   # per model call, incl. failed attempts

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

    def as_dict(self) -> dict:
        return {"calls": self.calls, "cache_hits": self.cache_hits, "input_tokens": self.input_tokens,
                "output_tokens": self.output_tokens, "total_tokens": self.total,
                "cost_usd": round(self.cost_usd, 6), "priced": self.priced,
                "failures": self.failures[-20:], "by_role": self.by_role, "calls_log": self.calls_log[-60:]}


def price_per_token(model: str) -> tuple[float, float] | None:
    """(input, output) USD per token from LiteLLM's bundled price table (no network). These are
    list prices for paid usage; free-tier calls cost nothing, so this is an estimate of what the
    same review would cost on a paid plan."""
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
    try:
        import litellm
    except ImportError:
        return None
    info = litellm.model_cost.get(model) or litellm.model_cost.get(model.split("/", 1)[-1])
    if not info or info.get("input_cost_per_token") is None:
        return None
    out = info.get("output_cost_per_token") or 0.0
    return float(info["input_cost_per_token"]), float(out)


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> float | None:
    p = price_per_token(model)
    return None if p is None else input_tokens * p[0] + output_tokens * p[1]


def classify_error(exc: BaseException) -> tuple[str, float]:
    """-> (kind, cooldown seconds). kind 'fatal' disables the slot for the run."""
    name = type(exc).__name__
    status = getattr(exc, "status_code", None)
    text = str(exc).lower()
    if name in ("AuthenticationError", "PermissionDeniedError", "NotFoundError") or status in (401, 403, 404):
        return "fatal", 0
    if name == "RateLimitError" or status == 429 or "rate limit" in text or "quota" in text:
        retry = getattr(exc, "retry_after", None)
        return "rate_limited", float(retry) if retry else 60.0
    if name in ("Timeout", "APITimeoutError", "TimeoutError") or isinstance(exc, asyncio.TimeoutError):
        return "timeout", 120.0
    if name in ("BadRequestError", "ContextWindowExceededError", "UnsupportedParamsError") or status == 400:
        return "bad_request", 0   # this model can't take this request; try the next one
    return "transient", 30.0


class ResponseCache:
    """Disk cache keyed by prompt hash. In Actions the dir is persisted with actions/cache, so a
    re-run on the same diff costs zero tokens."""

    def __init__(self, directory: str | None):
        self.dir = Path(directory) if directory else None
        if self.dir:
            self.dir.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        assert self.dir is not None   # callers check self.dir first
        return self.dir / f"{key}.json"

    def get(self, key: str) -> str | None:
        if not self.dir or not self._path(key).exists():
            return None
        try:
            return json.loads(self._path(key).read_text(encoding="utf-8"))["text"]
        except (OSError, ValueError, KeyError):
            return None

    def put(self, key: str, text: str) -> None:
        if self.dir and text:
            self._path(key).write_text(json.dumps({"text": text}), encoding="utf-8")


# inner model factory: (model, api_key, timeout, max_tokens, extra) -> BaseLlm. Swapped in tests.
InnerFactory = Callable[[str, str, float, int, dict], BaseLlm]


def litellm_factory(model: str, key: str, timeout: float, max_tokens: int, extra: dict) -> BaseLlm:
    os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")  # no network fetch at import
    import litellm
    from google.adk.models.lite_llm import LiteLlm
    litellm.suppress_debug_info = True
    if max_tokens:
        extra = {**extra, "max_tokens": max_tokens}
    return LiteLlm(model=model, api_key=key, timeout=timeout, num_retries=0, drop_params=True, **extra)


def gateway_key(env: dict[str, str], auth_var: str, manager=None) -> str | None:
    """Gateway key, per the template contract: `auth` names an env var holding a secret-store secret
    name; it takes priority over API_KEY_SECRET, then LITELLM_API_KEY_SECRET. Never a direct key."""
    secret_name = env.get(auth_var) or env.get("API_KEY_SECRET") or env.get("LITELLM_API_KEY_SECRET")
    if not secret_name:
        return None
    if manager is None:
        from ..secrets_manager import SecretsManager
        manager = SecretsManager()
    return manager.get_secret(secret_name)


class ModelPool:
    def __init__(self, slots: list[Slot], *, budget_tokens: int, cache: ResponseCache | None = None,
                 inner_factory: InnerFactory = litellm_factory, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Any] = asyncio.sleep):
        self.slots = slots
        self.budget = budget_tokens
        self.cache = cache or ResponseCache(None)
        self.usage = Usage()
        self._factory, self._clock, self._sleep = inner_factory, clock, sleep

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None, *, secrets=None, **kw: Any) -> ModelPool:
        env = env if env is not None else dict(os.environ)
        providers = kw.pop("providers", None) or default_providers(env)
        slots = []
        for pname, spec in providers.items():
            if spec.api_base:     # AI gateway: one key from the secret store
                auth = (_CFG.get("providers", {}).get(pname) or {}).get("auth", "LITELLM_API_KEY_SECRET")
                keys = [k for k in [gateway_key(env, auth, secrets)] if k]
            else:
                prefix = spec.key_prefix or f"{pname.upper()}_KEY_"
                keys = [env[k] for k in sorted(env)
                        if k.startswith(prefix) and not k.endswith("_SECRET") and env[k]]
            for i, key in enumerate(keys, start=1):
                for model in spec.models:
                    slots.append(Slot(provider=pname, index=i, key=key, model=model, spec=spec))
        budget = int(env.get("AI_REVIEW_TOKEN_BUDGET", "120000"))
        cache = ResponseCache(env.get("AI_REVIEW_CACHE_DIR"))
        return cls(slots, budget_tokens=budget, cache=cache, **kw)

    @property
    def remaining(self) -> int:
        return self.budget - self.usage.total

    def candidates(self, role: str) -> list[Slot]:
        """Preference order: provider routing, then a role-specific rotation of keys (spreads
        parallel reviewers across keys), then model order within a key. Providers present but not
        routed for this role (e.g. the gateway) come last."""
        out: list[Slot] = []
        routed = ROUTING.get(role, ("gemini", "groq"))
        present = list(dict.fromkeys(s.provider for s in self.slots))
        for provider in [*routed, *(p for p in present if p not in routed)]:
            pslots = [s for s in self.slots if s.provider == provider]
            if not pslots:
                continue
            n_keys = max(s.index for s in pslots)
            # explicit offset (not a hash): roles that run in parallel start on different keys
            start = ROLE_OFFSET.get(role, 0) % n_keys
            order = [(start + i) % n_keys + 1 for i in range(n_keys)]
            models = list(dict.fromkeys(s.model for s in pslots))
            # first pass: each key's preferred model; then fallback models
            for model in models:
                for idx in order:
                    out += [s for s in pslots if s.index == idx and s.model == model]
        return out

    async def _pace(self, slot: Slot) -> None:
        interval = 60.0 / max(slot.spec.rpm, 1)
        wait = slot.last_call + interval - self._clock()
        if wait > 0:
            await self._sleep(wait)
        slot.last_call = self._clock()

    def _role_usage(self, role: str) -> dict:
        return self.usage.by_role.setdefault(role, {"calls": 0, "tokens": 0, "model": None, "cached": False})

    async def generate(self, role: str, request: LlmRequest) -> LlmResponse:
        key = cache_key(role, request)
        if (hit := self.cache.get(key)) is not None:
            self.usage.cache_hits += 1
            self._role_usage(role)["cached"] = True
            now = round(time.time(), 3)
            self.usage.calls_log.append({"role": role, "model": "cache", "key": None, "status": "cached",
                                         "start": now, "end": now, "input_tokens": 0, "output_tokens": 0,
                                         "cost_usd": 0.0})
            return _text_response(hit)
        if self.remaining <= 0:
            raise BudgetExceeded(f"token budget {self.budget} spent")

        errors: list[str] = []
        bad_requests = 0
        slow_providers: set[str] = set()
        for slot in self.candidates(role):
            if not slot.available(self._clock()):
                continue
            if bad_requests >= MAX_BAD_REQUESTS:
                break   # the request itself is the problem; more keys won't fix it
            if slot.provider in slow_providers:
                continue    # a timeout means the model is slow, not the key: try the other provider
            async with slot.lock:
                await self._pace(slot)
                slot.calls += 1
                self.usage.calls += 1
                inner = self._factory(slot.model, slot.key, slot.spec.timeout, slot.spec.max_tokens,
                                      dict(slot.spec.extra))
                # ADK stamps the agent's model name ("pool/<role>") on the request, and LiteLlm
                # prefers request.model over its own — so it must be the concrete slot model.
                slot_request = request.model_copy(update={"model": slot.model})
                started = time.time()
                try:
                    resp = await asyncio.wait_for(_one(inner, slot_request), slot.spec.timeout + 15)
                except Exception as exc:  # noqa: BLE001 — classify and fail over
                    kind, cool = classify_error(exc)
                    slot.failures += 1
                    msg = f"{role}@{slot.name}: {kind} ({type(exc).__name__}: {str(exc)[:120]})"
                    errors.append(msg)
                    self.usage.failures.append(msg)
                    self._log_call(role, slot, started, kind, 0, 0)
                    log.warning(msg)
                    if kind == "fatal":
                        slot.disabled = kind
                    elif kind == "bad_request":
                        bad_requests += 1
                    elif cool:
                        slot.cooldown_until = self._clock() + cool
                    if kind == "timeout":
                        slow_providers.add(slot.provider)
                    continue
            self._account(role, slot, resp, started)
            text = response_text(resp)
            if not text.strip():
                errors.append(f"{role}@{slot.name}: empty response")
                continue
            self.cache.put(key, text)
            return resp
        raise AllModelsFailed("; ".join(errors) or f"no available model slot for role {role!r}")

    def _account(self, role: str, slot: Slot, resp: LlmResponse, started: float) -> None:
        um = resp.usage_metadata
        inp = (um.prompt_token_count or 0) if um else 0
        out = ((um.candidates_token_count or 0) + (um.thoughts_token_count or 0)) if um else 0
        if um and um.total_token_count and not out:
            out = max(0, um.total_token_count - inp)
        self.usage.input_tokens += inp
        self.usage.output_tokens += out
        cost = self._log_call(role, slot, started, "ok", inp, out)
        r = self._role_usage(role)
        r["calls"] += 1
        r["tokens"] += inp + out
        r["model"] = slot.name
        r["cost_usd"] = round(r.get("cost_usd", 0.0) + (cost or 0.0), 6)

    def _log_call(self, role: str, slot: Slot, started: float, status: str, inp: int, out: int) -> float | None:
        cost = estimate_cost(slot.model, inp, out) if status == "ok" else 0.0
        if cost is None:
            self.usage.priced = False
        else:
            self.usage.cost_usd += cost
        self.usage.calls_log.append({
            "role": role, "model": slot.model, "key": slot.index, "status": status,
            "start": round(started, 3), "end": round(time.time(), 3),
            "input_tokens": inp, "output_tokens": out,
            "cost_usd": None if cost is None else round(cost, 6)})
        return cost


async def _one(inner: BaseLlm, request: LlmRequest) -> LlmResponse:
    last: LlmResponse | None = None
    async for r in inner.generate_content_async(request, stream=False):
        last = r
    if last is None:
        raise RuntimeError("model returned no response")
    if last.error_code and not response_text(last):
        raise RuntimeError(f"model error {last.error_code}: {last.error_message}")
    return last


def response_text(resp: LlmResponse) -> str:
    if not resp.content or not resp.content.parts:
        return ""
    return "".join(p.text or "" for p in resp.content.parts if not getattr(p, "thought", False))


def _text_response(text: str) -> LlmResponse:
    return LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))


def cache_key(role: str, request: LlmRequest) -> str:
    sys_inst = ""
    if request.config and request.config.system_instruction:
        si = request.config.system_instruction
        sys_inst = si if isinstance(si, str) else json.dumps(
            si.model_dump(mode="json", exclude_none=True) if hasattr(si, "model_dump") else str(si))
    contents = [c.model_dump(mode="json", exclude_none=True) for c in request.contents or []]
    raw = json.dumps([PROMPT_VERSION, role, sys_inst, contents], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


class PooledLlm(BaseLlm):
    """ADK model for one reviewer role, backed by the shared pool."""

    model_config = ConfigDict(arbitrary_types_allowed=True)
    _pool: ModelPool = PrivateAttr()
    _role: str = PrivateAttr()

    def __init__(self, pool: ModelPool, role: str):
        super().__init__(model=f"pool/{role}")
        self._pool, self._role = pool, role

    async def generate_content_async(self, llm_request: LlmRequest,
                                     stream: bool = False) -> AsyncGenerator[LlmResponse, None]:
        try:
            yield await self._pool.generate(self._role, llm_request)
        except (BudgetExceeded, AllModelsFailed) as exc:
            reason = "budget" if isinstance(exc, BudgetExceeded) else "unavailable"
            yield _text_response(json.dumps({"error": reason, "detail": str(exc)[:300]}))
