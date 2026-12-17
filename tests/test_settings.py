"""Template contract: *_SECRET resolution, settings, LiteLLM gateway provider."""

from latest_ai_development.models.pool import ModelPool, default_providers, gateway_key, gateway_mode
from latest_ai_development.settings import Settings, resolve_secrets


class FakeManager:
    def __init__(self, store=None):
        self.store, self.asked = store, []

    def get_secret(self, name, key=None):
        self.asked.append(name)
        return name if self.store is None else self.store.get(name)   # None store = local mode (as-is)


def test_secret_names_resolve_into_plain_vars_without_overwriting():
    env = {"GITHUB_TOKEN_SECRET": "gh-secret", "GEMINI_KEY_2_SECRET": "g2", "GROQ_KEY_1": "explicit",
           "GROQ_KEY_1_SECRET": "ignored", "GEMINIAI_API_KEY_SECRET": "g1", "EMPTY_SECRET": ""}
    mgr = FakeManager({"gh-secret": "ghp_x", "g2": "AIza2", "g1": "AIza1"})
    done = resolve_secrets(env, mgr)
    assert env["GITHUB_TOKEN"] == "ghp_x" and env["GEMINI_KEY_2"] == "AIza2"
    assert env["GEMINI_KEY_1"] == "AIza1"                       # template provider name -> pool slot 1
    assert env["GROQ_KEY_1"] == "explicit" and "ignored" not in mgr.asked
    assert "EMPTY" not in env and set(done) == {"GITHUB_TOKEN", "GEMINI_KEY_1", "GEMINI_KEY_2"}


def test_local_mode_uses_value_as_is():
    env = {"GROQ_KEY_1_SECRET": "gsk_raw"}
    resolve_secrets(env, FakeManager())
    assert env["GROQ_KEY_1"] == "gsk_raw"


def test_pool_never_uses_secret_names_as_keys():
    env = {"GEMINI_KEY_1": "real", "GEMINI_KEY_1_SECRET": "name-not-key"}
    pool = ModelPool.from_env(env)
    assert {s.key for s in pool.slots} == {"real"}


def test_root_path_normalisation():
    assert Settings(api_root_path="testing/").normalized_api_root_path == "/testing"
    assert Settings(api_root_path="").normalized_api_root_path == ""


def test_default_is_key_pool_and_gateway_is_opt_in():
    assert not gateway_mode({}) and set(default_providers({})) == {"gemini", "groq"}
    gw = default_providers({"PROVIDER": "litellm"})
    assert set(gw) == {"litellm"}
    spec = gw["litellm"]
    assert spec.models[0].startswith("openai/") and spec.max_tokens == 0 and spec.api_base.endswith("/v1")
    assert spec.extra == {"api_base": spec.api_base}              # nothing gateway-managed is forwarded


def test_gateway_key_comes_from_secret_store_only():
    mgr = FakeManager({"gw-secret": "sk-gw", "generic": "sk-generic"})
    assert gateway_key({"LITELLM_API_KEY_SECRET": "gw-secret"}, "LITELLM_API_KEY_SECRET", mgr) == "sk-gw"
    assert gateway_key({"MyAlias_SECRET": "gw-secret", "API_KEY_SECRET": "generic"}, "MyAlias_SECRET", mgr) == "sk-gw"
    assert gateway_key({"API_KEY_SECRET": "generic"}, "MyAlias_SECRET", mgr) == "sk-generic"
    assert gateway_key({"LITELLM_API_KEY": "sk-direct"}, "LITELLM_API_KEY_SECRET", mgr) is None


def test_gateway_pool_serves_every_role():
    env = {"PROVIDER": "LITELLM", "LITELLM_API_KEY_SECRET": "gw-secret", "GEMINI_KEY_1": "unused"}
    pool = ModelPool.from_env(env, secrets=FakeManager({"gw-secret": "sk-gw"}))
    assert {s.provider for s in pool.slots} == {"litellm"} and pool.slots[0].key == "sk-gw"
    for role in ("triage", "correctness", "security", "verify", "explain"):
        assert pool.candidates(role) and pool.candidates(role)[0].provider == "litellm"
