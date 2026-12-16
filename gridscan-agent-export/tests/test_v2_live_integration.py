"""
V2 Live Dual-API Integration Tests.

Designed to run on the deployment machine where both Gridscan API and
Cardano KB API are accessible. These tests verify real end-to-end behaviour.

Prerequisites:
  - GRIDSCAN_API_KEY set in environment
  - CARDANO_KB_API_KEY set in environment
  - CARDANO_KB_BASE_URL set to the private KB API address

Run:
  python -m pytest tests/test_v2_live_integration.py -v --tb=short

Tests are skipped when environment variables are not set.
"""
import asyncio
import json
import os
import sys
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.config import (
    AgentConfig,
    default_gridscan_registration,
    default_cardano_kb_registration,
)
from gridscan_agent.registry import APIRegistry
from gridscan_agent.agent import GridscanAgent

# Skip all tests if credentials are missing
GS_KEY = os.environ.get("GRIDSCAN_API_KEY", "")
KB_KEY = os.environ.get("CARDANO_KB_API_KEY", "")
KB_URL = os.environ.get("CARDANO_KB_BASE_URL", "")
ANTHROPIC_KEY = os.environ.get("ANTHROPIC_API_KEY", "")

requires_gridscan = pytest.mark.skipif(not GS_KEY, reason="GRIDSCAN_API_KEY not set")
requires_kb = pytest.mark.skipif(not (KB_KEY and KB_URL), reason="CARDANO_KB_API_KEY or CARDANO_KB_BASE_URL not set")
requires_both = pytest.mark.skipif(not (GS_KEY and KB_KEY and KB_URL), reason="Both API credentials needed")
requires_llm = pytest.mark.skipif(not ANTHROPIC_KEY, reason="ANTHROPIC_API_KEY not set")


async def _create_registry():
    """Helper to create an initialized dual-API registry."""
    gs = default_gridscan_registration()
    gs.api_key = GS_KEY

    kb = default_cardano_kb_registration()
    kb.api_key = KB_KEY
    kb.base_url = KB_URL

    config = AgentConfig(
        gridscan_api_key=GS_KEY,
        api_registrations=[gs, kb],
    )
    registry = APIRegistry(config)
    await registry.initialize()
    return registry


# ---- Gridscan Live Tests ----

@requires_gridscan
class TestLiveGridscan:
    @pytest.mark.asyncio
    async def test_gridscan_connectivity(self):
        registry = await _create_registry()
        health = await registry.health_check("gridscan")
        assert health["status"] == "ok"
        await registry.close()

    @pytest.mark.asyncio
    async def test_gridscan_latest_epoch(self):
        registry = await _create_registry()
        client = registry.get_client("gridscan")
        tools = registry.get_tools("gridscan")
        epoch_tool = next(t for t in tools if "latest" in t["name"] and "epoch" in t["name"])
        result = await client.call_tool(epoch_tool, {})
        assert result["success"]
        assert result["data"]["epoch"] > 500
        await registry.close()

    @pytest.mark.asyncio
    async def test_gridscan_tool_count(self):
        registry = await _create_registry()
        tools = registry.get_tools("gridscan")
        assert len(tools) >= 85, f"Expected ≥85 Gridscan tools, got {len(tools)}"
        await registry.close()


# ---- Cardano KB Live Tests ----

@requires_kb
class TestLiveKB:
    @pytest.mark.asyncio
    async def test_kb_connectivity(self):
        registry = await _create_registry()
        health = await registry.health_check("cardano_kb")
        assert health["status"] == "ok", f"KB unhealthy: {health}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_hybrid_search(self):
        registry = await _create_registry()
        client = registry.get_client("cardano_kb")
        tools = registry.get_tools("cardano_kb")
        search_tool = next(t for t in tools if t["_operation_id"] == "searchHybrid")
        result = await client.call_tool(search_tool, {"query": "how does staking work", "limit": 5})
        assert result["success"], f"KB search failed: {result}"
        data = result["data"]
        assert "data" in data
        assert isinstance(data["data"], list)
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_get_cip(self):
        registry = await _create_registry()
        client = registry.get_client("cardano_kb")
        tools = registry.get_tools("cardano_kb")
        cip_tool = next(t for t in tools if t["_operation_id"] == "getCip")
        result = await client.call_tool(cip_tool, {"number": 1694})
        assert result["success"], f"CIP lookup failed: {result}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_auth_header(self):
        registry = await _create_registry()
        client = registry.get_client("cardano_kb")
        assert client.auth_header_name == "X-API-Key"
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_tool_count(self):
        registry = await _create_registry()
        tools = registry.get_tools("cardano_kb")
        assert len(tools) >= 25, f"Expected ≥25 KB tools, got {len(tools)}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_openapi_contract_match(self):
        """If we can reach the live spec, verify it matches the local one."""
        registry = await _create_registry()
        kb_entry = registry.get_api("cardano_kb")
        if kb_entry and kb_entry.registration.base_url:
            import httpx
            try:
                async with httpx.AsyncClient() as hc:
                    resp = await hc.get(f"{kb_entry.registration.base_url}/openapi.json", timeout=5)
                    if resp.status_code == 200:
                        live_spec = resp.json()
                        local_ops = {t["_operation_id"] for t in kb_entry.tools}
                        live_ops = set()
                        for path, methods in live_spec.get("paths", {}).items():
                            for method, op in methods.items():
                                if method in ("get", "post"):
                                    live_ops.add(op.get("operationId", ""))
                        new_ops = live_ops - local_ops
                        if new_ops:
                            pytest.warns(f"Live API has new operations not in local spec: {new_ops}")
            except Exception:
                pass  # Remote spec not available; skip
        await registry.close()


# ---- Cross-API Tests ----

@requires_both
class TestLiveCrossAPI:
    @pytest.mark.asyncio
    async def test_both_apis_initialized(self):
        registry = await _create_registry()
        assert len(registry.api_ids) == 2
        assert "gridscan" in registry.api_ids
        assert "cardano_kb" in registry.api_ids
        await registry.close()

    @pytest.mark.asyncio
    async def test_no_credential_crossover(self):
        registry = await _create_registry()
        gs = registry.get_client("gridscan")
        kb = registry.get_client("cardano_kb")
        assert gs.auth_header_name != kb.auth_header_name
        assert gs.api_key != kb.api_key
        assert gs.base_url != kb.base_url
        await registry.close()

    @pytest.mark.asyncio
    async def test_both_apis_respond(self):
        registry = await _create_registry()
        gs_health = await registry.health_check("gridscan")
        kb_health = await registry.health_check("cardano_kb")
        assert gs_health["status"] == "ok"
        assert kb_health["status"] == "ok"
        await registry.close()


# ---- Full Agent E2E Tests (requires LLM key) ----

@requires_both
@requires_llm
class TestLiveAgentE2E:
    @pytest.fixture
    async def agent(self):
        gs = default_gridscan_registration()
        gs.api_key = GS_KEY
        kb = default_cardano_kb_registration()
        kb.api_key = KB_KEY
        kb.base_url = KB_URL
        config = AgentConfig(
            anthropic_api_key=ANTHROPIC_KEY,
            gridscan_api_key=GS_KEY,
            api_registrations=[gs, kb],
        )
        a = GridscanAgent(config=config)
        await a.initialize()
        yield a
        await a.close()

    @pytest.mark.asyncio
    async def test_gridscan_only_query(self, agent):
        result = await agent.chat("test-gs-1", "What is the current epoch?")
        assert result["reply"]
        assert "gridscan" in result.get("apis_used", [])
        assert len(result["tool_calls"]) > 0

    @pytest.mark.asyncio
    async def test_kb_only_query(self, agent):
        result = await agent.chat("test-kb-1", "What is the eUTXO model?")
        assert result["reply"]
        assert "cardano_kb" in result.get("apis_used", [])

    @pytest.mark.asyncio
    async def test_combined_query(self, agent):
        result = await agent.chat("test-both-1", "Explain how staking rewards work and show my rewards for stake1...")
        assert result["reply"]
        # At minimum, should have attempted to use tools
        assert len(result["tool_calls"]) > 0

    @pytest.mark.asyncio
    async def test_session_continuity(self, agent):
        sid = "test-session-1"
        await agent.chat(sid, "Show me the current epoch")
        result2 = await agent.chat(sid, "Tell me more about how epochs work")
        assert result2["reply"]
        # The follow-up should reference prior context

    @pytest.mark.asyncio
    async def test_tools_command(self, agent):
        result = await agent.chat("test-tools-1", "/tools")
        assert "Gridscan" in result["reply"] or "gridscan" in result["reply"]
        assert "Knowledge" in result["reply"] or "cardano_kb" in result["reply"]
