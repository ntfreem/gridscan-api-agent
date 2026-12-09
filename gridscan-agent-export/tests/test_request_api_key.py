"""A key sent with /api/chat is used for that request only, and never stored."""
import asyncio

from gridscan_agent.agent import GridscanAgent, request_api_key


def test_request_key_overrides_the_operator_key_for_that_request_only():
    agent = GridscanAgent(anthropic_api_key="sk-ant-operator", gridscan_api_key="test")
    assert agent._build_litellm_params([], "s")["api_key"] == "sk-ant-operator"

    async def one(key):
        token = request_api_key.set(key)
        try:
            await asyncio.sleep(0)
            return agent._build_litellm_params([], "s")["api_key"]
        finally:
            request_api_key.reset(token)

    async def both():
        return await asyncio.gather(one("sk-ant-bridgebot-key"), one(""))
    assert asyncio.run(both()) == ["sk-ant-bridgebot-key", "sk-ant-operator"]   # never mixed
    assert agent._build_litellm_params([], "s")["api_key"] == "sk-ant-operator"   # reset afterwards


def test_chat_request_hides_the_key():
    from gridscan_agent.test_server import ChatRequest
    req = ChatRequest(message="hi", api_key="sk-ant-secret")
    assert "sk-ant-secret" not in repr(req)
