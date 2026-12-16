"""Claude 5.x models accept only the default temperature: the agent must not fail every chat on them."""
import litellm

from gridscan_agent.agent import GridscanAgent
from gridscan_agent.config import AgentConfig


def _params(model):
    agent = GridscanAgent.__new__(GridscanAgent)
    agent.config = AgentConfig(anthropic_api_key="k", model=model)
    agent._tools_openai_format = []
    agent._use_emergent = False
    return agent._build_litellm_params([{"role": "user", "content": "hi"}], "sys")


def test_unsupported_temperature_is_dropped_not_fatal():
    params = _params("claude-sonnet-5-5")
    assert params["drop_params"] is True
    mapped = litellm.get_optional_params(model=params["model"].split("/", 1)[1], custom_llm_provider="anthropic",
                                         temperature=params["temperature"], max_tokens=10, drop_params=True)
    assert "temperature" not in mapped


def test_older_models_still_get_the_low_temperature():
    params = _params("claude-sonnet-4-6")
    mapped = litellm.get_optional_params(model="claude-sonnet-4-6", custom_llm_provider="anthropic",
                                         temperature=params["temperature"], max_tokens=10, drop_params=True)
    assert mapped.get("temperature") == 0.1
