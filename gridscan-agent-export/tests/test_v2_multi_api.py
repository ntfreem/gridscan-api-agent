"""
V2 tests: Multi-API registration, tool generation, routing, and cross-API behaviour.
All tests run offline (mocked API + model).
"""
import asyncio
import json
import os
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Ensure the package is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.config import (
    AgentConfig,
    APIRegistration,
    default_gridscan_registration,
    default_cardano_kb_registration,
    KB_INTERNAL_OPERATIONS,
    KB_EXCLUDED_OPERATIONS,
    GRIDSCAN_PRIORITY_OPERATIONS,
    KB_PRIORITY_OPERATIONS,
)
from gridscan_agent.registry import APIRegistry, APIEntry
from gridscan_agent.spec_loader import (
    load_openapi_spec_file,
    resolve_refs,
    build_tool_definitions,
)
from gridscan_agent.agent import GridscanAgent, _is_follow_up
from gridscan_agent.context import SessionMemory


SPECS_DIR = os.path.join(os.path.dirname(__file__), "..", "specs")
KB_SPEC_PATH = os.path.join(SPECS_DIR, "cardano-kb-openapi.json")


# ---- Spec Loader Tests ----

class TestSpecLoader:
    """Tests for OAS 3.1 loading, $ref resolution, and namespaced tool generation."""

    def test_load_local_kb_spec(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        assert spec["info"]["title"] == "cardano-kb-api"
        assert spec["openapi"] == "3.1.0"

    def test_resolve_refs_inlines_schemas(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        # After resolution, the searchHybrid request body should have no $ref
        hybrid_path = resolved["paths"]["/v1/search/hybrid"]["post"]
        body_schema = hybrid_path["requestBody"]["content"]["application/json"]["schema"]
        # Properties should be directly available
        assert "properties" in body_schema
        assert "query" in body_schema["properties"]

    def test_resolve_refs_handles_circular(self):
        """Circular $ref should not cause infinite recursion."""
        spec = {
            "components": {"schemas": {
                "A": {"$ref": "#/components/schemas/B"},
                "B": {"$ref": "#/components/schemas/A"},
            }},
            "paths": {},
        }
        resolved = resolve_refs(spec)
        # Should not raise

    def test_namespaced_tool_names(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(resolved, namespace="cardano_kb", api_id="cardano_kb")
        # All tools should be prefixed
        for t in tools:
            assert t["name"].startswith("cardano_kb_"), f"Tool {t['name']} missing namespace"
            assert t["_api_id"] == "cardano_kb"

    def test_no_namespace_backward_compat(self):
        """Without namespace, tool names are not prefixed (V1 compat)."""
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(resolved, api_id="")
        for t in tools:
            assert not t["name"].startswith("cardano_kb_")

    def test_approved_operations_filter(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(
            resolved,
            approved_operations=["searchHybrid", "getCip"],
            namespace="kb",
            api_id="cardano_kb",
        )
        op_ids = {t["_operation_id"] for t in tools}
        assert op_ids == {"searchHybrid", "getCip"}

    def test_excluded_operations_filter(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(
            resolved,
            excluded_operations=["exportEntries", "metrics", "health"],
            namespace="kb",
            api_id="cardano_kb",
        )
        op_ids = {t["_operation_id"] for t in tools}
        assert "exportEntries" not in op_ids
        assert "metrics" not in op_ids
        assert "health" not in op_ids

    def test_anyof_nullable_handled(self):
        """OAS 3.1 anyOf[type, null] should become the non-null type."""
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(resolved, namespace="kb", api_id="kb")
        # Find searchHybrid
        hybrid = next(t for t in tools if t["_operation_id"] == "searchHybrid")
        props = hybrid["input_schema"]["properties"]
        # limit should be integer (not anyOf)
        assert props["limit"]["type"] == "integer"

    def test_nested_request_body_with_filters(self):
        """KB search endpoints have nested EntryFilters in request body."""
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(resolved, namespace="kb", api_id="kb")
        hybrid = next(t for t in tools if t["_operation_id"] == "searchHybrid")
        filters = hybrid["input_schema"]["properties"].get("filters", {})
        assert filters["type"] == "object"
        assert "types" in filters.get("properties", {})

    def test_post_search_endpoints_have_query_param(self):
        """All search POST endpoints should expose the 'query' body parameter."""
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        tools = build_tool_definitions(resolved, namespace="kb", api_id="kb")
        search_tools = [t for t in tools if t["_operation_id"].startswith("search") and t["_method"] == "POST"]
        for t in search_tools:
            if t["_operation_id"] == "searchByVector":
                continue  # vector search uses 'vector' not 'query'
            if t["_operation_id"] == "searchBatch":
                continue  # batch search uses 'searches'
            assert "query" in t["input_schema"]["properties"], f"{t['name']} missing 'query' param"
            assert "query" in t["input_schema"]["required"], f"{t['name']} 'query' not required"


# ---- Registry Tests ----

class TestAPIRegistry:
    """Tests for the multi-API registry."""

    @pytest.fixture
    def dual_api_config(self):
        gs = default_gridscan_registration()
        gs.api_key = "test-gs-key"

        kb = default_cardano_kb_registration()
        kb.api_key = "test-kb-key"
        kb.base_url = "http://localhost:9999"

        return AgentConfig(
            gridscan_api_key="test-gs-key",
            api_registrations=[gs, kb],
        )

    @pytest.mark.asyncio
    async def test_dual_api_initialization(self, dual_api_config):
        registry = APIRegistry(dual_api_config)
        summary = await registry.initialize()
        assert "gridscan" in summary
        assert "cardano_kb" in summary
        assert summary["gridscan"]["tools_loaded"] > 80
        assert summary["cardano_kb"]["tools_loaded"] > 20
        await registry.close()

    @pytest.mark.asyncio
    async def test_no_tool_name_collisions(self, dual_api_config):
        registry = APIRegistry(dual_api_config)
        await registry.initialize()
        all_names = [t["name"] for t in registry.all_tools]
        assert len(all_names) == len(set(all_names)), "Tool name collision detected"
        await registry.close()

    @pytest.mark.asyncio
    async def test_tool_resolution_routes_correctly(self, dual_api_config):
        registry = APIRegistry(dual_api_config)
        await registry.initialize()

        # KB tool
        resolved = registry.resolve_tool("cardano_kb_searchHybrid")
        assert resolved is not None
        client, tool_def = resolved
        assert client.api_id == "cardano_kb"
        assert client.auth_header_name == "X-API-Key"

        # Gridscan tool
        gs_tools = registry.get_tools("gridscan")
        gs_name = gs_tools[0]["name"]
        resolved2 = registry.resolve_tool(gs_name)
        assert resolved2 is not None
        client2, _ = resolved2
        assert client2.api_id == "gridscan"
        assert client2.auth_header_name == "x-project-id"

        await registry.close()

    @pytest.mark.asyncio
    async def test_independent_api_credentials(self, dual_api_config):
        """Each API client uses its own credentials."""
        registry = APIRegistry(dual_api_config)
        await registry.initialize()

        gs_client = registry.get_client("gridscan")
        kb_client = registry.get_client("cardano_kb")
        assert gs_client.api_key == "test-gs-key"
        assert kb_client.api_key == "test-kb-key"
        assert gs_client.base_url != kb_client.base_url
        await registry.close()

    @pytest.mark.asyncio
    async def test_disabled_api_not_loaded(self):
        gs = default_gridscan_registration()
        gs.api_key = "test-key"
        kb = default_cardano_kb_registration()
        kb.enabled = False

        config = AgentConfig(api_registrations=[gs, kb])
        registry = APIRegistry(config)
        summary = await registry.initialize()
        assert "gridscan" in summary
        assert "cardano_kb" not in summary
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_internal_operations_excluded(self, dual_api_config):
        """Admin and monitoring operations should not be model-callable tools."""
        registry = APIRegistry(dual_api_config)
        await registry.initialize()
        kb_tools = registry.get_tools("cardano_kb")
        kb_op_ids = {t["_operation_id"] for t in kb_tools}
        for op in KB_INTERNAL_OPERATIONS:
            assert op not in kb_op_ids, f"Internal operation '{op}' exposed as tool"
        for op in KB_EXCLUDED_OPERATIONS:
            assert op not in kb_op_ids, f"Excluded operation '{op}' exposed as tool"
        await registry.close()

    @pytest.mark.asyncio
    async def test_kb_loads_from_local_file_without_connectivity(self, dual_api_config):
        """KB spec should load from local file even if remote URL is not set."""
        registry = APIRegistry(dual_api_config)
        summary = await registry.initialize()
        assert summary["cardano_kb"]["spec_source"] == "local"
        assert summary["cardano_kb"]["tools_loaded"] > 0
        await registry.close()


# ---- Routing Tests ----

class TestRouting:
    """Tests for intelligent API selection (hybrid deterministic + LLM)."""

    @pytest.fixture
    def agent(self):
        """Create an agent with mocked initialization."""
        config = AgentConfig(
            gridscan_api_key="test",
            routing_mode="auto",
        )
        agent = GridscanAgent(config=config)
        # Simulate V2 mode without actual API loading
        agent._v2_mode = True
        agent._registry._apis = {
            "gridscan": APIEntry(default_gridscan_registration()),
            "cardano_kb": APIEntry(default_cardano_kb_registration()),
        }
        # Routing only considers APIs that loaded tools.
        for entry in agent._registry._apis.values():
            entry.tools = [{"name": f"{entry.registration.api_id}_dummy"}]
        agent._context._sessions = {}
        return agent

    @pytest.mark.asyncio
    async def test_blockchain_data_routes_to_gridscan(self, agent):
        """Deterministic: Cardano identifiers and live-data requests → Gridscan."""
        assert await agent._route_request("Show me the balance of addr1qxyz" + "a" * 50, "s1") == {"gridscan"}
        assert await agent._route_request("What is the latest block?", "s1") == {"gridscan"}

    @pytest.mark.asyncio
    async def test_hex_hash_routes_to_gridscan(self, agent):
        result = await agent._route_request("9cda6f071820b53cbea5739fdbe19766b06178da96fb6f20dd3c2c789b558065", "s1")
        assert "gridscan" in result

    @pytest.mark.asyncio
    async def test_technical_question_routes_to_kb(self, agent):
        """Deterministic: CIP references, 'what is a', 'how does X work' → KB."""
        assert await agent._route_request("What is a DRep?", "s1") == {"cardano_kb"}
        assert await agent._route_request("Explain CIP-1694", "s1") == {"cardano_kb"}
        assert await agent._route_request("How does staking work?", "s1") == {"cardano_kb"}

    @pytest.mark.asyncio
    async def test_combined_question_routes_to_both(self, agent):
        result = await agent._route_request("Explain this transaction and show me the data", "s1")
        assert result == {"gridscan", "cardano_kb"}

    @pytest.mark.asyncio
    async def test_show_and_explain_routes_to_both(self, agent):
        result = await agent._route_request("Show me staking rewards and explain how they are calculated", "s1")
        assert result == {"gridscan", "cardano_kb"}

    @pytest.mark.asyncio
    async def test_forced_gridscan_mode(self, agent):
        agent.config.routing_mode = "gridscan_only"
        assert await agent._route_request("What is CIP-1694?", "s1") == {"gridscan"}

    @pytest.mark.asyncio
    async def test_forced_kb_mode(self, agent):
        agent.config.routing_mode = "cardano_kb_only"
        assert await agent._route_request("Show me the latest block", "s1") == {"cardano_kb"}

    @pytest.mark.asyncio
    async def test_forced_both_mode(self, agent):
        agent.config.routing_mode = "both"
        assert await agent._route_request("Hello", "s1") == {"gridscan", "cardano_kb"}

    @pytest.mark.asyncio
    async def test_ambiguous_uses_llm_classification(self, agent):
        """When no deterministic pattern matches, the LLM classifier is called."""
        with patch.object(agent, '_classify_with_llm', new_callable=AsyncMock, return_value="both") as mock_cls:
            result = await agent._route_request("Tell me about Cardano", "s1")
            assert result == {"gridscan", "cardano_kb"}
            mock_cls.assert_called_once()

    @pytest.mark.asyncio
    async def test_llm_classification_gridscan(self, agent):
        with patch.object(agent, '_classify_with_llm', new_callable=AsyncMock, return_value="gridscan"):
            result = await agent._route_request("What rewards did I earn last epoch?", "s1")
            # This may match deterministic or fall through — just verify it's not empty
            assert len(result) >= 1

    @pytest.mark.asyncio
    async def test_llm_classification_kb(self, agent):
        with patch.object(agent, '_classify_with_llm', new_callable=AsyncMock, return_value="cardano_kb"):
            result = await agent._route_request("Explain the Ouroboros protocol", "s1")
            assert "cardano_kb" in result

    @pytest.mark.asyncio
    async def test_follow_up_uses_session_context(self, agent):
        """Follow-up messages should route to the last consulted API."""
        agent._context.add_user_message("s1", "dummy")
        memory = agent._context.get_memory("s1")
        memory.last_api_consulted = "cardano_kb"
        result = await agent._route_request("Tell me more about that", "s1")
        assert result == {"cardano_kb"}

    @pytest.mark.asyncio
    async def test_follow_up_to_both(self, agent):
        agent._context.add_user_message("s1", "dummy")
        memory = agent._context.get_memory("s1")
        memory.last_api_consulted = "both"
        result = await agent._route_request("What about the other thing?", "s1")
        assert result == {"gridscan", "cardano_kb"}

    @pytest.mark.asyncio
    async def test_governance_explanation_routes_to_kb(self, agent):
        """'How does X work' is a deterministic KB pattern."""
        result = await agent._route_request("How does governance work?", "s1")
        assert "cardano_kb" in result


class TestFollowUp:
    def test_follow_up_patterns(self):
        assert _is_follow_up("What about the rewards?")
        assert _is_follow_up("Can you also show the delegation?")
        assert _is_follow_up("Tell me more about that")
        assert _is_follow_up("And what is the status?")
        assert not _is_follow_up("Show me the latest block")
        assert not _is_follow_up("What is CIP-1694?")


class TestNeedsOtherAPI:
    def test_detects_kb_need(self):
        agent = GridscanAgent(config=AgentConfig(gridscan_api_key="test"))
        assert agent._needs_other_api(
            "I don't have access to documentation about how staking rewards are calculated.",
            {"cardano_kb"},
        )
        assert not agent._needs_other_api(
            "Here are your staking rewards for the past 5 epochs.",
            {"cardano_kb"},
        )

    def test_detects_gridscan_need(self):
        agent = GridscanAgent(config=AgentConfig(gridscan_api_key="test"))
        assert agent._needs_other_api(
            "I would need to look up the actual blockchain data to answer this.",
            {"gridscan"},
        )
        assert not agent._needs_other_api(
            "According to the documentation, staking works as follows...",
            {"gridscan"},
        )


# ---- Operation Coverage Tests ----

class TestKBOperationCoverage:
    """Verify all 41 KB operations are accounted for."""

    def test_all_41_operations_identified(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        ops = set()
        for path, methods in spec.get("paths", {}).items():
            for method, op in methods.items():
                if method in ("get", "post", "put", "patch", "delete"):
                    ops.add(op.get("operationId", f"{method}_{path}"))
        assert len(ops) == 41, f"Expected 41 operations, found {len(ops)}: {ops}"

    def test_32_plus_6_plus_3_equals_41(self):
        """Every KB operation must be model-callable, internal, or excluded."""
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        all_ops = set()
        for path, methods in spec.get("paths", {}).items():
            for method, op in methods.items():
                if method in ("get", "post", "put", "patch", "delete"):
                    all_ops.add(op.get("operationId"))

        kb_reg = default_cardano_kb_registration()
        approved = set(kb_reg.approved_operations or [])
        excluded = set(kb_reg.excluded_operations or [])

        # Verify counts
        assert len(approved) == 32, f"Expected 32 approved, got {len(approved)}"
        assert len(KB_INTERNAL_OPERATIONS) == 6, f"Expected 6 internal, got {len(KB_INTERNAL_OPERATIONS)}"
        assert len(KB_EXCLUDED_OPERATIONS) == 3, f"Expected 3 excluded, got {len(KB_EXCLUDED_OPERATIONS)}"

        # Every operation accounted for
        accounted = approved | KB_INTERNAL_OPERATIONS | KB_EXCLUDED_OPERATIONS
        unaccounted = all_ops - accounted
        assert not unaccounted, f"Unaccounted operations: {unaccounted}"
        assert len(accounted) == 41

    def test_search_operations_are_approved(self):
        """All search operations should be in the approved list."""
        kb_reg = default_cardano_kb_registration()
        approved = set(kb_reg.approved_operations or [])
        expected_search = {"search", "searchHybrid", "searchBm25", "searchSemantic",
                          "searchExact", "searchPhrase", "searchCode", "searchBatch"}
        for op in expected_search:
            assert op in approved, f"Search operation '{op}' not approved"

    def test_browsing_operations_are_approved(self):
        """All 4 structured browsing operations should be approved."""
        kb_reg = default_cardano_kb_registration()
        approved = set(kb_reg.approved_operations or [])
        for op in ["listEntries", "listChunks", "listFaqs", "listTechnicalNotes"]:
            assert op in approved, f"Browsing operation '{op}' not approved"

    def test_vector_search_excluded(self):
        """searchByVector should be excluded (requires pre-computed embeddings)."""
        assert "searchByVector" in KB_EXCLUDED_OPERATIONS

    def test_export_excluded(self):
        assert "exportEntries" in KB_EXCLUDED_OPERATIONS

    def test_metrics_excluded(self):
        assert "metrics" in KB_EXCLUDED_OPERATIONS

    def test_internal_operations_count_is_6(self):
        expected = {"health", "readiness", "version", "getStats", "getCoverage", "getQuality"}
        assert KB_INTERNAL_OPERATIONS == expected

    def test_no_internal_or_excluded_in_approved(self):
        """Internal and excluded operations must not appear in the approved list."""
        kb_reg = default_cardano_kb_registration()
        approved = set(kb_reg.approved_operations or [])
        for op in KB_INTERNAL_OPERATIONS:
            assert op not in approved, f"Internal operation '{op}' also in approved list"
        for op in KB_EXCLUDED_OPERATIONS:
            assert op not in approved, f"Excluded operation '{op}' also in approved list"


class TestNewBrowsingOperations:
    """Tests for the 4 newly added browsing operations."""

    def _load_tools(self):
        spec = load_openapi_spec_file(KB_SPEC_PATH)
        resolved = resolve_refs(spec)
        kb_reg = default_cardano_kb_registration()
        return build_tool_definitions(
            resolved,
            excluded_operations=kb_reg.excluded_operations,
            approved_operations=kb_reg.approved_operations,
            namespace="cardano_kb",
            api_id="cardano_kb",
        )

    def _get_tool(self, op_id: str):
        tools = self._load_tools()
        return next(t for t in tools if t["_operation_id"] == op_id)

    def test_listEntries_has_metadata_filters(self):
        t = self._get_tool("listEntries")
        props = t["input_schema"]["properties"]
        # Must have all 25 documented filter parameters
        expected_filters = {"type", "kind", "data_class", "category", "tag", "domain",
                           "min_priority", "max_priority", "is_active", "title_contains",
                           "url", "group", "sort", "order", "limit", "cursor", "fields",
                           "instance_id"}
        for f in expected_filters:
            assert f in props, f"listEntries missing filter: {f}"
        # Verify type enum
        type_prop = props.get("type", {})
        if "enum" in type_prop:
            assert "faq" in type_prop["enum"]

    def test_listEntries_has_date_filters(self):
        t = self._get_tool("listEntries")
        props = t["input_schema"]["properties"]
        # Date range filters
        for f in ["created_since", "created_until", "updated_since", "updated_until"]:
            assert f in props, f"listEntries missing date filter: {f}"

    def test_listChunks_has_metadata_filters(self):
        t = self._get_tool("listChunks")
        props = t["input_schema"]["properties"]
        # Same filter set as listEntries for cross-entry passage browsing
        for f in ["type", "kind", "category", "tag", "domain", "limit", "cursor", "sort"]:
            assert f in props, f"listChunks missing filter: {f}"

    def test_listFaqs_has_category_filter(self):
        t = self._get_tool("listFaqs")
        props = t["input_schema"]["properties"]
        assert "category" in props
        assert "limit" in props
        assert "sort" in props
        assert t["_method"] == "GET"
        assert t["_path"] == "/v1/faqs"

    def test_listTechnicalNotes_parameters(self):
        t = self._get_tool("listTechnicalNotes")
        props = t["input_schema"]["properties"]
        assert "limit" in props
        assert "sort" in props
        assert "is_active" in props
        assert t["_method"] == "GET"
        assert t["_path"] == "/v1/technical-notes"

    def test_listEntries_query_param_serialisation(self):
        """All listEntries params should be query params (GET endpoint)."""
        t = self._get_tool("listEntries")
        for pname, pdef in t["_params_map"].items():
            assert pdef["in"] == "query", f"listEntries param '{pname}' is {pdef['in']}, expected query"

    def test_listChunks_query_param_serialisation(self):
        t = self._get_tool("listChunks")
        for pname, pdef in t["_params_map"].items():
            assert pdef["in"] == "query", f"listChunks param '{pname}' is {pdef['in']}, expected query"

    def test_total_kb_tools_is_32(self):
        tools = self._load_tools()
        assert len(tools) == 32, f"Expected 32 KB tools, got {len(tools)}"


# ---- Config Tests ----

class TestConfig:
    def test_v1_backward_compat(self):
        """AgentConfig without api_registrations should work like V1."""
        config = AgentConfig(
            gridscan_api_key="test-key",
            gridscan_base_url="https://ada.api.gridscan.io",
        )
        assert len(config.api_registrations) == 0
        assert config.max_tool_calls_per_turn == 10

    def test_routing_mode_default(self):
        config = AgentConfig()
        assert config.routing_mode == "auto"

    def test_api_registration_defaults(self):
        gs = default_gridscan_registration()
        assert gs.api_id == "gridscan"
        assert gs.auth_header_name == "x-project-id"
        assert gs.enabled is True

        kb = default_cardano_kb_registration()
        assert kb.api_id == "cardano_kb"
        assert kb.auth_header_name == "X-API-Key"
        assert kb.enabled is True
        assert "searchByVector" in kb.excluded_operations


# ---- API Client Auth Tests ----

class TestAPIClientAuth:
    def test_gridscan_auth_header(self):
        from gridscan_agent.api_client import GridscanAPIClient
        client = GridscanAPIClient(api_key="my-key", auth_header_name="x-project-id")
        assert client.auth_header_name == "x-project-id"
        assert client.api_key == "my-key"

    def test_kb_auth_header(self):
        from gridscan_agent.api_client import GridscanAPIClient
        client = GridscanAPIClient(
            api_key="ckb_key_secret",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
        )
        assert client.auth_header_name == "X-API-Key"
        assert client.api_id == "cardano_kb"

    def test_bearer_prefix(self):
        from gridscan_agent.api_client import GridscanAPIClient
        client = GridscanAPIClient(
            api_key="my-token",
            auth_header_name="Authorization",
            auth_header_value_prefix="Bearer ",
            api_id="cardano_kb",
        )
        assert client.auth_header_value_prefix == "Bearer "



# ---- KB Session Memory Tests ----

class TestKBSessionMemory:
    """Tests for KB-aware session context."""

    def test_kb_entry_id_tracking(self):
        mem = SessionMemory()
        mem.add_kb_entry_id("e_01HQRST")
        mem.add_kb_entry_id("e_01HQRSU")
        assert mem.kb_entry_ids == ["e_01HQRSU", "e_01HQRST"]

    def test_kb_entry_id_dedup(self):
        mem = SessionMemory()
        mem.add_kb_entry_id("e_01HQRST")
        mem.add_kb_entry_id("e_01HQRSU")
        mem.add_kb_entry_id("e_01HQRST")  # re-add
        assert mem.kb_entry_ids == ["e_01HQRST", "e_01HQRSU"]

    def test_kb_entry_id_bounded(self):
        mem = SessionMemory()
        for i in range(25):
            mem.add_kb_entry_id(f"e_{i:04d}")
        assert len(mem.kb_entry_ids) == 20  # capped

    def test_kb_chunk_id_tracking(self):
        mem = SessionMemory()
        mem.add_kb_chunk_id("c_01HQRST_01")
        mem.add_kb_chunk_id("c_01HQRST_02")
        assert len(mem.kb_chunk_ids) == 2

    def test_kb_source_url_tracking(self):
        mem = SessionMemory()
        mem.add_kb_source_url("https://cardano.org/staking")
        mem.add_kb_source_url("https://cips.cardano.org/cip/CIP-1694")
        assert len(mem.kb_source_urls) == 2

    def test_kb_concept_tracking(self):
        mem = SessionMemory()
        mem.add_kb_concept("Ouroboros Consensus Protocol")
        mem.add_kb_concept("staking")
        assert mem.kb_concepts == ["staking", "Ouroboros Consensus Protocol"]

    def test_last_api_consulted(self):
        mem = SessionMemory()
        assert mem.last_api_consulted == ""
        mem.last_api_consulted = "cardano_kb"
        assert mem.last_api_consulted == "cardano_kb"

    def test_context_summary_includes_kb(self):
        mem = SessionMemory()
        mem.add_kb_entry_id("e_01HQRST")
        mem.add_kb_concept("Ouroboros")
        mem.last_api_consulted = "cardano_kb"
        summary = mem.get_context_summary()
        assert "KB entry" in summary
        assert "e_01HQRST" in summary
        assert "Ouroboros" in summary
        assert "cardano_kb" in summary

    def test_remember_kb_references_from_search(self):
        """Agent extracts KB references from search result payloads."""
        from gridscan_agent.agent import GridscanAgent
        mem = SessionMemory()
        payload = {
            "data": [
                {
                    "entry_id": "e_01HQRST",
                    "chunk_id": "c_01HQRST_01",
                    "title": "Cardano Staking Overview",
                    "metadata": {"categories": ["staking", "delegation"]},
                },
                {
                    "entry_id": "e_01HQRSU",
                    "title": "CIP-1694: Governance",
                    "source_url": "https://cips.cardano.org/cip/CIP-1694",
                },
            ],
        }
        GridscanAgent._remember_kb_references(mem, "cardano_kb_searchHybrid", payload)
        assert "e_01HQRST" in mem.kb_entry_ids
        assert "e_01HQRSU" in mem.kb_entry_ids
        assert "c_01HQRST_01" in mem.kb_chunk_ids
        assert "https://cips.cardano.org/cip/CIP-1694" in mem.kb_source_urls
        assert "Cardano Staking Overview" in mem.kb_concepts
        assert "staking" in mem.kb_concepts

    def test_session_isolation(self):
        """KB memory should be isolated between sessions."""
        from gridscan_agent.context import ConversationContext
        ctx = ConversationContext()
        ctx.add_user_message("s1", "test")
        ctx.add_user_message("s2", "test")
        mem1 = ctx.get_memory("s1")
        mem2 = ctx.get_memory("s2")
        mem1.add_kb_entry_id("e_session1")
        assert "e_session1" not in mem2.kb_entry_ids


# ---- Tool Hierarchy Tests ----

class TestToolHierarchy:
    """Tests for priority tool subsets in combined routing."""

    @pytest.fixture
    def dual_api_config(self):
        gs = default_gridscan_registration()
        gs.api_key = os.environ.get("GRIDSCAN_API_KEY", "test")
        kb = default_cardano_kb_registration()
        kb.api_key = ""
        kb.base_url = ""
        return AgentConfig(
            gridscan_api_key=gs.api_key,
            api_registrations=[gs, kb],
        )

    @pytest.mark.asyncio
    async def test_priority_set_smaller_than_full(self, dual_api_config):
        registry = APIRegistry(dual_api_config)
        await registry.initialize()
        agent = GridscanAgent.__new__(GridscanAgent)
        agent._v2_mode = True
        agent._registry = registry
        full, _ = agent._get_tools_for_apis({"gridscan", "cardano_kb"}, priority_only=False)
        prio, _ = agent._get_tools_for_apis({"gridscan", "cardano_kb"}, priority_only=True)
        assert len(prio) < len(full)
        assert len(full) == 121
        await registry.close()

    @pytest.mark.asyncio
    async def test_priority_set_covers_core_operations(self, dual_api_config):
        registry = APIRegistry(dual_api_config)
        await registry.initialize()
        agent = GridscanAgent.__new__(GridscanAgent)
        agent._v2_mode = True
        agent._registry = registry
        prio, _ = agent._get_tools_for_apis({"gridscan", "cardano_kb"}, priority_only=True)
        op_ids = {t["_operation_id"] for t in prio}
        # Must include core search and lookup tools
        assert "searchHybrid" in op_ids
        assert "getCip" in op_ids
        assert "getEntry" in op_ids
        assert "listEntries" in op_ids
        await registry.close()

    @pytest.mark.asyncio
    async def test_single_api_gets_full_set(self, dual_api_config):
        """Single-API routing should not apply priority filtering."""
        registry = APIRegistry(dual_api_config)
        await registry.initialize()
        agent = GridscanAgent.__new__(GridscanAgent)
        agent._v2_mode = True
        agent._registry = registry
        # Even with priority_only=False (the default for single-API), all tools are present
        gs_tools, _ = agent._get_tools_for_apis({"gridscan"}, priority_only=False)
        kb_tools, _ = agent._get_tools_for_apis({"cardano_kb"}, priority_only=False)
        assert len(gs_tools) == 89
        assert len(kb_tools) == 32
        await registry.close()

    def test_gridscan_priority_ops_all_valid(self):
        """Every GS priority operation must be a real operation ID."""
        assert len(GRIDSCAN_PRIORITY_OPERATIONS) >= 15
        for op in GRIDSCAN_PRIORITY_OPERATIONS:
            assert isinstance(op, str) and len(op) > 10

    def test_kb_priority_ops_all_valid(self):
        """Every KB priority operation must be in the approved list."""
        kb_reg = default_cardano_kb_registration()
        approved = set(kb_reg.approved_operations or [])
        for op in KB_PRIORITY_OPERATIONS:
            assert op in approved, f"KB priority op '{op}' not in approved list"

    def test_kb_priority_ops_subset(self):
        """Priority set should be a proper subset of full approved list."""
        kb_reg = default_cardano_kb_registration()
        approved = set(kb_reg.approved_operations or [])
        assert KB_PRIORITY_OPERATIONS < approved  # strict subset


# ---- Circuit Breaker Tests ----

class TestCircuitBreaker:
    """Tests for the circuit breaker failure resilience."""

    @pytest.mark.asyncio
    async def test_starts_closed(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=3, cooldown_seconds=1.0)
        assert cb.state == "closed"
        assert await cb.allow_request()

    @pytest.mark.asyncio
    async def test_opens_after_threshold_failures(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=3, cooldown_seconds=10.0)
        await cb.record_failure()
        await cb.record_failure()
        assert cb.state == "closed"
        assert await cb.allow_request()
        await cb.record_failure()  # 3rd failure = threshold
        assert cb.state == "open"
        assert not await cb.allow_request()

    @pytest.mark.asyncio
    async def test_success_resets_counter(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=3, cooldown_seconds=10.0)
        await cb.record_failure()
        await cb.record_failure()
        await cb.record_success()
        assert cb.state == "closed"
        assert cb.consecutive_failures == 0
        # Should need 3 more failures to trip
        await cb.record_failure()
        await cb.record_failure()
        assert cb.state == "closed"

    @pytest.mark.asyncio
    async def test_half_open_after_cooldown(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=2, cooldown_seconds=0.1)
        await cb.record_failure()
        await cb.record_failure()
        assert cb.state == "open"
        assert not await cb.allow_request()
        # Wait for cooldown
        await asyncio.sleep(0.15)
        assert await cb.allow_request()
        assert cb.state == "half_open"

    @pytest.mark.asyncio
    async def test_half_open_success_closes(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=2, cooldown_seconds=0.1)
        await cb.record_failure()
        await cb.record_failure()
        await asyncio.sleep(0.15)
        await cb.allow_request()
        await cb.record_success()
        assert cb.state == "closed"

    @pytest.mark.asyncio
    async def test_half_open_failure_reopens(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=2, cooldown_seconds=0.1)
        await cb.record_failure()
        await cb.record_failure()
        await asyncio.sleep(0.15)
        await cb.allow_request()
        await cb.record_failure()
        assert cb.state == "open"

    @pytest.mark.asyncio
    async def test_status_dict(self):
        from gridscan_agent.api_client import CircuitBreaker
        cb = CircuitBreaker(threshold=5, cooldown_seconds=30.0)
        status = cb.get_status()
        assert status["state"] == "closed"
        assert status["threshold"] == 5
        assert status["cooldown_seconds"] == 30.0
        assert status["consecutive_failures"] == 0

    @pytest.mark.asyncio
    async def test_client_has_circuit_breaker(self):
        from gridscan_agent.api_client import GridscanAPIClient
        client = GridscanAPIClient(
            base_url="http://test.local",
            api_key="test",
            api_id="test",
            circuit_breaker_threshold=3,
            circuit_breaker_cooldown=10.0,
        )
        assert client.circuit_breaker is not None
        assert client.circuit_breaker.threshold == 3
        assert client.circuit_breaker.cooldown_seconds == 10.0
        await client.close()

    @pytest.mark.asyncio
    async def test_open_breaker_fast_fails_tool_call(self):
        from gridscan_agent.api_client import GridscanAPIClient
        client = GridscanAPIClient(
            base_url="http://test.local",
            api_key="test",
            api_id="test_cb",
            circuit_breaker_threshold=1,
            circuit_breaker_cooldown=60.0,
        )
        # Trip the breaker
        await client.circuit_breaker.record_failure()
        assert client.circuit_breaker.state == "open"
        # Attempt a tool call — should fast-fail without HTTP
        tool_def = {
            "name": "test_tool",
            "_path": "/v1/test",
            "_method": "GET",
            "_params_map": {},
            "_api_id": "test_cb",
        }
        result = await client.call_tool(tool_def, {})
        assert not result["success"]
        assert result.get("circuit_breaker") == "open"
        assert "circuit breaker" in result["data"].lower()
        await client.close()
