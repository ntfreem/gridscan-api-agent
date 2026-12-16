"""
V2 Comprehensive Live Cardano KB Verification Suite.

Covers ALL 32 approved Cardano KB operations with structured verification
including metadata filters, pagination, batch retrieval, search methods,
document reconstruction, provenance, and permission enforcement.

Prerequisites:
  - CARDANO_KB_API_KEY set (with appropriate scope)
  - CARDANO_KB_BASE_URL set to the private KB API address

For elevated scope tests:
  - CARDANO_KB_INTERNAL_API_KEY set (with kb.internal scope)

Run:
  python -m pytest tests/test_v2_live_kb_comprehensive.py -v --tb=short

All tests are skipped when environment variables are not set.
This suite is designed for the target deployment machine.
"""
import asyncio
import json
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.config import (
    AgentConfig,
    default_gridscan_registration,
    default_cardano_kb_registration,
)
from gridscan_agent.registry import APIRegistry

# Environment
KB_KEY = os.environ.get("CARDANO_KB_API_KEY", "")
KB_URL = os.environ.get("CARDANO_KB_BASE_URL", "")
KB_INTERNAL_KEY = os.environ.get("CARDANO_KB_INTERNAL_API_KEY", "")
GS_KEY = os.environ.get("GRIDSCAN_API_KEY", "")

requires_kb = pytest.mark.skipif(
    not (KB_KEY and KB_URL),
    reason="CARDANO_KB_API_KEY and CARDANO_KB_BASE_URL not set"
)
requires_kb_internal = pytest.mark.skipif(
    not (KB_INTERNAL_KEY and KB_URL),
    reason="CARDANO_KB_INTERNAL_API_KEY not set (requires kb.internal scope)"
)


async def _create_kb_registry(api_key: str | None = None):
    """Create an initialized registry with the KB API."""
    gs = default_gridscan_registration()
    gs.api_key = GS_KEY or "placeholder"

    kb = default_cardano_kb_registration()
    kb.api_key = api_key or KB_KEY
    kb.base_url = KB_URL

    config = AgentConfig(
        gridscan_api_key=gs.api_key,
        api_registrations=[gs, kb],
    )
    registry = APIRegistry(config)
    await registry.initialize()
    return registry


def _get_tool(registry, operation_id: str):
    """Get a KB tool by operation ID."""
    tools = registry.get_tools("cardano_kb")
    return next(t for t in tools if t["_operation_id"] == operation_id)


# ==========================
# 1. Connectivity & Health
# ==========================

@requires_kb
class TestKBConnectivity:
    @pytest.mark.asyncio
    async def test_health_endpoint(self):
        registry = await _create_kb_registry()
        health = await registry.health_check("cardano_kb")
        assert health["status"] == "ok", f"KB unhealthy: {health}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_tool_count_is_32(self):
        registry = await _create_kb_registry()
        tools = registry.get_tools("cardano_kb")
        assert len(tools) == 32, f"Expected 32 KB tools, got {len(tools)}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_auth_header_sent(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        assert client.auth_header_name == "X-API-Key"
        assert client.api_key == KB_KEY
        await registry.close()


# ==========================
# 2. Search Operations (8)
# ==========================

@requires_kb
class TestKBSearchOperations:
    """All 8 search operations with live API."""

    @pytest.mark.asyncio
    async def test_search_general(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "search")
        result = await client.call_tool(tool, {"query": "staking rewards", "limit": 3})
        assert result["success"], f"search failed: {result}"
        assert isinstance(result["data"]["data"], list)
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchHybrid(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchHybrid")
        result = await client.call_tool(tool, {"query": "how does staking work", "limit": 5})
        assert result["success"]
        data = result["data"]
        assert "data" in data
        assert "meta" in data
        assert data["meta"].get("method") in ("hybrid", None)
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchBm25(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchBm25")
        result = await client.call_tool(tool, {"query": "Ouroboros Praos", "limit": 3})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchSemantic(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchSemantic")
        result = await client.call_tool(tool, {"query": "proof of stake consensus", "limit": 3})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchExact(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchExact")
        result = await client.call_tool(tool, {"query": "eUTXO", "limit": 3})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchPhrase(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchPhrase")
        result = await client.call_tool(tool, {"query": "Cardano Improvement Proposal", "limit": 3})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchCode(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchCode")
        result = await client.call_tool(tool, {"query": "plutus validator", "limit": 3})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_searchBatch(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchBatch")
        result = await client.call_tool(tool, {
            "searches": [
                {"query": "staking", "method": "hybrid", "limit": 2},
                {"query": "governance", "method": "bm25", "limit": 2},
            ]
        })
        assert result["success"]
        # Batch should return multiple result sets
        assert isinstance(result["data"], (dict, list))
        await registry.close()


# ==========================
# 3. Direct Resource Access (5)
# ==========================

@requires_kb
class TestKBDirectAccess:
    """Direct resource retrieval operations."""

    @pytest.mark.asyncio
    async def test_getCip(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "getCip")
        result = await client.call_tool(tool, {"number": 30})  # the KB holds a subset of CIPs; 1694 isn't in it
        assert result["success"], f"getCip failed: {result}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_getEntry_from_search(self):
        """Search first, then retrieve the full entry."""
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        # Find an entry
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "staking", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries:
            entry_id = entries[0].get("entry_id")
            if entry_id:
                entry_tool = _get_tool(registry, "getEntry")
                result = await client.call_tool(entry_tool, {"entry_id": entry_id})
                assert result["success"], f"getEntry({entry_id}) failed: {result}"
        await registry.close()

    @pytest.mark.asyncio
    async def test_getChunk_from_search(self):
        """Search first, then retrieve a specific chunk."""
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "delegation", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries:
            chunk_id = entries[0].get("chunk_id")
            if chunk_id:
                chunk_tool = _get_tool(registry, "getChunk")
                result = await client.call_tool(chunk_tool, {"chunk_id": chunk_id})
                assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listEntryParts(self):
        """List the parts/sections of an entry."""
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        # Get an entry first
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "governance", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries:
            entry_id = entries[0].get("entry_id")
            if entry_id:
                parts_tool = _get_tool(registry, "listEntryParts")
                result = await client.call_tool(parts_tool, {"entry_id": entry_id})
                assert result["success"]
                assert isinstance(result["data"], (dict, list))
        await registry.close()

    @pytest.mark.asyncio
    async def test_reconstructEntry(self):
        """Rebuild a complete document from parts."""
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "CIP", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries:
            entry_id = entries[0].get("entry_id")
            if entry_id:
                reconstruct_tool = _get_tool(registry, "reconstructEntry")
                result = await client.call_tool(reconstruct_tool, {"entry_id": entry_id})
                assert result["success"]
        await registry.close()


# ==========================
# 4. Batch Operations (2)
# ==========================

@requires_kb
class TestKBBatchOperations:
    @pytest.mark.asyncio
    async def test_batchGetEntries(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        # Find entries first
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "Cardano", "limit": 3})
        assert search_result["success"]
        entry_ids = [e["entry_id"] for e in search_result["data"]["data"] if "entry_id" in e][:3]
        if len(entry_ids) >= 2:
            batch_tool = _get_tool(registry, "batchGetEntries")
            result = await client.call_tool(batch_tool, {"ids": entry_ids})
            assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_batchGetChunks(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "staking", "limit": 3})
        assert search_result["success"]
        chunk_ids = [e["chunk_id"] for e in search_result["data"]["data"] if "chunk_id" in e][:3]
        if len(chunk_ids) >= 2:
            batch_tool = _get_tool(registry, "batchGetChunks")
            result = await client.call_tool(batch_tool, {"ids": chunk_ids})
            assert result["success"]
        await registry.close()


# ==========================
# 5. Structured Browsing (4)
# ==========================

@requires_kb
class TestKBStructuredBrowsing:
    """Metadata-filtered browsing operations."""

    @pytest.mark.asyncio
    async def test_listEntries_basic(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listEntries")
        result = await client.call_tool(tool, {"limit": 5})
        assert result["success"]
        data = result["data"]
        assert "data" in data
        assert isinstance(data["data"], list)
        await registry.close()

    @pytest.mark.asyncio
    async def test_listEntries_category_filter(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        # First discover what categories exist
        cat_tool = _get_tool(registry, "listCategories")
        cat_result = await client.call_tool(cat_tool, {})
        if cat_result["success"] and cat_result["data"]:
            categories = cat_result["data"]
            if isinstance(categories, dict) and "data" in categories:
                categories = categories["data"]
            if isinstance(categories, list) and len(categories) > 0:
                cat = categories[0] if isinstance(categories[0], str) else categories[0].get("name", "")
                if cat:
                    tool = _get_tool(registry, "listEntries")
                    result = await client.call_tool(tool, {"category": cat, "limit": 5})
                    assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listEntries_pagination(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listEntries")
        # Page 1
        r1 = await client.call_tool(tool, {"limit": 2, "sort": "created_at", "order": "desc"})
        assert r1["success"]
        meta = r1["data"].get("meta", {})
        cursor = meta.get("cursor")
        # Page 2 (if cursor available)
        if cursor:
            r2 = await client.call_tool(tool, {"limit": 2, "cursor": cursor})
            assert r2["success"]
            # Pages should not be identical
            ids_1 = {e.get("entry_id") for e in r1["data"]["data"]}
            ids_2 = {e.get("entry_id") for e in r2["data"]["data"]}
            assert ids_1 != ids_2 or len(ids_1) == 0
        await registry.close()

    @pytest.mark.asyncio
    async def test_listEntries_title_contains(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listEntries")
        result = await client.call_tool(tool, {"title_contains": "CIP", "limit": 5})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listChunks_basic(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listChunks")
        result = await client.call_tool(tool, {"limit": 5})
        assert result["success"]
        assert isinstance(result["data"]["data"], list)
        await registry.close()

    @pytest.mark.asyncio
    async def test_listFaqs(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listFaqs")
        result = await client.call_tool(tool, {"limit": 10})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listTechnicalNotes_with_read_scope(self):
        """With kb.read, listTechnicalNotes should return successfully (may be empty)."""
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listTechnicalNotes")
        result = await client.call_tool(tool, {"limit": 5})
        assert result["success"]
        # With kb.read, may return empty — that's correct behaviour
        await registry.close()


# ========================================
# 6. Elevated Scope: listTechnicalNotes
# ========================================

@requires_kb_internal
class TestKBInternalScope:
    """Tests requiring kb.internal scope."""

    @pytest.mark.asyncio
    async def test_listTechnicalNotes_with_internal_scope(self):
        """With kb.internal scope, listTechnicalNotes should return data."""
        registry = await _create_kb_registry(api_key=KB_INTERNAL_KEY)
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listTechnicalNotes")
        result = await client.call_tool(tool, {"limit": 5})
        assert result["success"]
        # With internal scope, should have data (if any exist)
        await registry.close()


# ==========================
# 7. Similarity & Related (2)
# ==========================

@requires_kb
class TestKBSimilarity:
    @pytest.mark.asyncio
    async def test_similarChunks(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        # Find a chunk first
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "staking", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries and "chunk_id" in entries[0]:
            tool = _get_tool(registry, "similarChunks")
            result = await client.call_tool(tool, {"chunk_id": entries[0]["chunk_id"]})
            assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_relatedEntries(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "governance", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries and "entry_id" in entries[0]:
            tool = _get_tool(registry, "relatedEntries")
            result = await client.call_tool(tool, {"entry_id": entries[0]["entry_id"]})
            assert result["success"]
        await registry.close()


# ==========================
# 8. Provenance (2)
# ==========================

@requires_kb
class TestKBProvenance:
    @pytest.mark.asyncio
    async def test_getEntryProvenance(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "CIP", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries and "entry_id" in entries[0]:
            tool = _get_tool(registry, "getEntryProvenance")
            result = await client.call_tool(tool, {"entry_id": entries[0]["entry_id"]})
            assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_getChunkProvenance(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        search_tool = _get_tool(registry, "searchHybrid")
        search_result = await client.call_tool(search_tool, {"query": "delegation", "limit": 1})
        assert search_result["success"]
        entries = search_result["data"]["data"]
        if entries and "chunk_id" in entries[0]:
            tool = _get_tool(registry, "getChunkProvenance")
            result = await client.call_tool(tool, {"chunk_id": entries[0]["chunk_id"]})
            assert result["success"]
        await registry.close()


# ==========================
# 9. Sources (2)
# ==========================

@requires_kb
class TestKBSources:
    @pytest.mark.asyncio
    async def test_listSources(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listSources")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_getSource_from_list(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        list_tool = _get_tool(registry, "listSources")
        list_result = await client.call_tool(list_tool, {})
        if list_result["success"]:
            sources = list_result["data"]
            if isinstance(sources, dict) and "data" in sources:
                sources = sources["data"]
            if isinstance(sources, list) and len(sources) > 0:
                source_id = sources[0].get("source_id") or sources[0].get("id")
                if source_id:
                    get_tool = _get_tool(registry, "getSource")
                    result = await client.call_tool(get_tool, {"source_id": source_id})
                    assert result["success"]
        await registry.close()


# ==========================
# 10. Discovery & Capabilities (7)
# ==========================

@requires_kb
class TestKBDiscovery:
    @pytest.mark.asyncio
    async def test_listCategories(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listCategories")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listTags(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listTags")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listSearchMethods(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listSearchMethods")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_getCapabilities(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "getCapabilities")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_getFreshness(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "getFreshness")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_listVectorSpaces(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listVectorSpaces")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()

    @pytest.mark.asyncio
    async def test_getLogicalSchema(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "getLogicalSchema")
        result = await client.call_tool(tool, {})
        assert result["success"]
        await registry.close()


# ==========================
# 11. Freshness (1)
# ==========================

@requires_kb
class TestKBFreshness:
    @pytest.mark.asyncio
    async def test_getFreshness_response_structure(self):
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "getFreshness")
        result = await client.call_tool(tool, {})
        assert result["success"]
        # Freshness should contain temporal information
        data = result["data"]
        assert isinstance(data, dict)
        await registry.close()


# ==========================
# 12. Permission Enforcement
# ==========================

@requires_kb
class TestKBPermissions:
    @pytest.mark.asyncio
    async def test_invalid_key_returns_401(self):
        """An invalid API key should return 401, not crash."""
        registry = await _create_kb_registry(api_key="invalid_key_12345")
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "searchHybrid")
        result = await client.call_tool(tool, {"query": "test", "limit": 1})
        # Should fail with 401 or 403
        assert not result["success"]
        assert result["status_code"] in (401, 403)
        await registry.close()

    @pytest.mark.asyncio
    async def test_listTechnicalNotes_scope_enforcement(self):
        """With kb.read key, listTechnicalNotes returns empty, not an error."""
        registry = await _create_kb_registry()
        client = registry.get_client("cardano_kb")
        tool = _get_tool(registry, "listTechnicalNotes")
        result = await client.call_tool(tool, {"limit": 5})
        # Should succeed (200) but may return empty data
        assert result["success"]
        await registry.close()
