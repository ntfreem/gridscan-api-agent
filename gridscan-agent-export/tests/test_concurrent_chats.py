"""Chats run concurrently, and each tool call is reported from its own result.

1. The model call was the synchronous litellm.completion() inside async chat(), so while one chat
   waited for Claude the whole server (every other chat, health checks) waited too.
2. Each tool call's endpoint/status/success were read from the shared API call log's last entry.
   A tool name the model made up makes no API call, so it was reported with the previous call's
   endpoint and success=True.
3. Now that loading the tools awaits, two first chats could both load them; the lock keeps it to
   one load, so no tool is listed twice (the model API rejects duplicate tool names)."""
import asyncio
import json
import os
import sys
import time
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gridscan_agent.agent as agent_mod  # noqa: E402
from gridscan_agent.agent import GridscanAgent  # noqa: E402

TOOL = {"name": "block_latest", "description": "d", "_path": "/api/blocks/latest", "_method": "GET",
        "_params_map": {}, "input_schema": {"type": "object", "properties": {}, "required": []}}
MODEL_SECONDS = 0.5


class FakeAPI:
    def __init__(self):
        self.call_log = []

    async def call_tool(self, tool_def, arguments):
        self.call_log.append({"endpoint": "GET /api/blocks/latest", "status": 200, "duration_ms": 1, "success": True})
        return {"success": True, "status_code": 200, "data": {"height": 1}, "endpoint": "GET /api/blocks/latest",
                "duration_ms": 1}

    async def close(self):
        pass


def _agent():
    a = GridscanAgent(anthropic_api_key="test", gridscan_api_key="test")
    a._api = FakeAPI()
    a._tools = [TOOL]
    a._tool_map = {"block_latest": TOOL}
    a._tools_openai_format = [{"type": "function", "function": {"name": "block_latest", "description": "d",
                                                                "parameters": TOOL["input_schema"]}}]
    a._initialized = True
    return a


def _reply(text=None, tool=None, call_id="c1"):
    calls = None
    if tool:
        calls = [SimpleNamespace(id=call_id, function=SimpleNamespace(name=tool, arguments="{}"))]
    msg = SimpleNamespace(tool_calls=calls, content=text or "")
    return SimpleNamespace(choices=[SimpleNamespace(message=msg)], usage=None)


def test_model_call_does_not_block_other_chats(monkeypatch):
    def completion(**params):              # what a blocking model call looks like
        time.sleep(MODEL_SECONDS)
        return _reply("done")

    async def acompletion(**params):
        await asyncio.sleep(MODEL_SECONDS)
        return _reply("done")

    monkeypatch.setattr(agent_mod.litellm, "completion", completion)
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    agent = _agent()

    async def two_chats():
        start = time.monotonic()
        results = await asyncio.gather(agent.chat("a", "hello"), agent.chat("b", "hello"))
        return time.monotonic() - start, results

    elapsed, results = asyncio.run(two_chats())
    assert [r["reply"] for r in results] == ["done", "done"]
    assert elapsed < MODEL_SECONDS * 1.6, f"chats ran one after the other ({elapsed:.2f}s)"


def test_unknown_tool_is_reported_as_failed_not_as_the_previous_call(monkeypatch):
    script = [_reply(tool="block_latest", call_id="c1"),
              _reply(tool="made_up_tool", call_id="c2"),
              _reply("done")]

    def completion(**params):
        return script.pop(0)

    async def acompletion(**params):
        return completion(**params)

    monkeypatch.setattr(agent_mod.litellm, "completion", completion)
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    agent = _agent()
    result = asyncio.run(agent.chat("s1", "latest block"))

    good, bad = result["tool_calls"]
    assert good["success"] is True and good["endpoint"] == "GET /api/blocks/latest" and good["status_code"] == 200
    assert bad["tool"] == "made_up_tool"
    assert bad["success"] is False and bad["endpoint"] == "made_up_tool" and bad["status_code"] == 0
    assert len(agent.api_call_log) == 1          # the made-up tool never reached the API


def test_concurrent_first_chats_load_the_tools_once(monkeypatch):
    loads = []

    def load_spec(url):
        loads.append(url)
        time.sleep(0.2)                        # slow enough that both chats wait on it
        return {"paths": {"/api/blocks/latest": {"get": {"operationId": "block_latest_api_blocks_latest_get"}},
                          "/api/epochs/latest": {"get": {"operationId": "epoch_latest_api_epochs_latest_get"}}}}

    async def acompletion(**params):
        return _reply("done")

    monkeypatch.setattr(agent_mod, "load_openapi_spec", load_spec)
    monkeypatch.setattr(agent_mod.litellm, "completion", lambda **params: _reply("done"))
    monkeypatch.setattr(agent_mod.litellm, "acompletion", acompletion)
    agent = GridscanAgent(anthropic_api_key="test", gridscan_api_key="test")

    async def two_chats():
        await asyncio.gather(agent.chat("a", "hi"), agent.chat("b", "hi"))
        await agent.close()

    asyncio.run(two_chats())
    names = [t["function"]["name"] for t in agent._tools_openai_format]
    assert len(loads) == 1
    assert sorted(names) == sorted(set(names)) and len(names) == 2, json.dumps(names)
