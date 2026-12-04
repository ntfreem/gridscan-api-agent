"""Sessions and the API call log stay bounded in a long-running process.

Before: sessions were never removed (cleanup_stale() existed but nothing called it), merely asking
for a session's memory created that session, and every API call was kept in the log forever."""
import asyncio
import os
import sys
from types import SimpleNamespace

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import gridscan_agent.context as context_mod  # noqa: E402
from gridscan_agent import AgentConfig, GridscanAgent  # noqa: E402
from gridscan_agent.api_client import GridscanAPIClient  # noqa: E402
from gridscan_agent.context import ConversationContext  # noqa: E402


@pytest.fixture
def clock(monkeypatch):
    now = [1_000_000.0]
    monkeypatch.setattr(context_mod, "time", SimpleNamespace(time=lambda: now[0]))
    return now


def test_idle_session_expires(clock):
    ctx = ConversationContext(session_ttl_seconds=60)
    ctx.add_user_message("a", "show me epoch 500")
    clock[0] += 61
    assert not ctx.has_session("a")
    assert ctx.list_sessions() == []
    ctx.add_user_message("a", "hello again")            # starts over, nothing remembered
    assert [m["content"] for m in ctx.get_messages("a")] == ["hello again"]
    assert ctx.get_memory("a").epochs == []


def test_active_session_is_kept(clock):
    ctx = ConversationContext(session_ttl_seconds=60)
    ctx.add_user_message("a", "one")
    clock[0] += 50
    ctx.add_user_message("a", "two")                    # activity resets the clock
    clock[0] += 50
    assert ctx.has_session("a") and len(ctx.get_messages("a")) == 2


def test_expired_sessions_are_freed_when_a_new_one_starts(clock):
    ctx = ConversationContext(session_ttl_seconds=60)
    ctx.add_user_message("a", "x")
    ctx.add_user_message("b", "x")
    clock[0] += 61
    ctx.add_user_message("c", "x")
    assert set(ctx._sessions) == {"c"}


def test_session_limit_drops_the_least_recently_active(clock):
    ctx = ConversationContext(max_sessions=3)
    for sid in ("s1", "s2", "s3"):
        ctx.add_user_message(sid, "x")
        clock[0] += 1
    ctx.add_user_message("s1", "still here")            # s1 is now the most recent
    clock[0] += 1
    ctx.add_user_message("s4", "x")
    assert sorted(ctx.list_sessions()) == ["s1", "s3", "s4"]


def test_zero_means_no_limit(clock):
    ctx = ConversationContext(session_ttl_seconds=0, max_sessions=0)
    for i in range(50):
        ctx.add_user_message(f"s{i}", "x")
    clock[0] += 10 ** 9
    assert len(ctx.list_sessions()) == 50


def test_reading_memory_of_an_unknown_session_does_not_create_it():
    agent = GridscanAgent(anthropic_api_key="test", gridscan_api_key="test")
    memory = agent.get_session_memory("never-used")
    assert memory["tx_hashes"] == [] and memory["last_entity"] == {"type": "", "value": ""}
    assert agent.list_sessions() == []


def test_call_log_is_capped_but_analytics_count_every_call():
    def handler(request):
        status = 404 if request.url.path.endswith("/missing") else 200
        return httpx.Response(status, json={"ok": status == 200})

    async def run():
        api = GridscanAPIClient(base_url="https://gridscan.test", max_log_entries=3)
        await api._client.aclose()
        api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        tool = {"name": "thing", "_path": "/api/{id}", "_method": "GET", "_params_map": {"id": {"in": "path"}}}
        for ident in ("1", "2", "missing", "4", "5"):
            await api.call_tool(tool, {"id": ident})
        await api.close()
        return api

    api = asyncio.run(run())
    assert [c["endpoint"] for c in api.call_log] == ["GET /api/missing", "GET /api/4", "GET /api/5"]
    stats = api.get_analytics()
    assert stats["total_calls"] == 5 and stats["total_errors"] == 1
    assert stats["endpoints"]["thing"]["calls"] == 5 and stats["endpoints"]["thing"]["errors"] == 1


def test_limits_come_from_agent_config():
    agent = GridscanAgent(config=AgentConfig(anthropic_api_key="t", gridscan_api_key="t",
                                             session_ttl_seconds=5, max_sessions=7, max_call_log_entries=9))
    assert agent._context.session_ttl_seconds == 5 and agent._context.max_sessions == 7
    assert agent._api._call_log.maxlen == 9
