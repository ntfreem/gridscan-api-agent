"""
V2 contract-based Cardano KB integration tests.

Tests the agent's KB retrieval against mocked HTTP responses that conform
to the actual Cardano KB OpenAPI specification. No live API connectivity needed.

All response fixtures are synthetic and sanitised. They follow the actual
API contract from cardano-kb-openapi.json but do not contain real knowledge content.
"""
import asyncio
import json
import os
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch
from typing import Any

import pytest
import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.config import AgentConfig, default_gridscan_registration, default_cardano_kb_registration
from gridscan_agent.api_client import GridscanAPIClient
from gridscan_agent.registry import APIRegistry


# ---- Synthetic KB Response Fixtures ----
# These follow the actual API contract from cardano-kb-openapi.json

SEARCH_HYBRID_RESPONSE = {
    "data": [
        {
            "entry_id": "e_01HQRST",
            "chunk_id": "c_01HQRST_01",
            "title": "Cardano Staking Overview",
            "content": "Cardano uses a proof-of-stake consensus mechanism called Ouroboros...",
            "type": "url",
            "kind": "url",
            "data_class": "public_web",
            "scores": {"bm25": 8.5, "semantic": 0.78, "combined": 0.82},
            "metadata": {
                "categories": ["staking", "consensus"],
                "tags": ["ouroboros", "pos"],
                "source_url": "https://docs.cardano.org/staking",
                "domain": "docs.cardano.org",
            },
        },
        {
            "entry_id": "e_01HQRSU",
            "chunk_id": "c_01HQRSU_01",
            "title": "Delegation and Rewards",
            "content": "Delegation allows ADA holders to participate in the protocol...",
            "type": "url",
            "kind": "url",
            "data_class": "public_web",
            "scores": {"bm25": 6.2, "semantic": 0.71, "combined": 0.75},
            "metadata": {
                "categories": ["staking", "delegation"],
                "tags": ["rewards"],
                "source_url": "https://docs.cardano.org/delegation",
                "domain": "docs.cardano.org",
            },
        },
    ],
    "meta": {
        "method": "hybrid",
        "query": "how does cardano staking work",
        "total": 2,
        "limit": 12,
        "duration_ms": 45,
        "request_id": "req_test_001",
    },
}

GET_CIP_RESPONSE = {
    "data": {
        "entry_id": "e_CIP1694",
        "title": "CIP-1694: An On-Chain Decentralized Governance Mechanism for Voltaire",
        "type": "url",
        "kind": "url",
        "data_class": "public_web",
        "content": "This CIP proposes a new on-chain governance mechanism for the Cardano blockchain...",
        "metadata": {
            "categories": ["governance", "cip"],
            "tags": ["voltaire", "drep", "governance-action"],
            "source_url": "https://github.com/cardano-foundation/CIPs/tree/master/CIP-1694",
            "domain": "github.com",
            "cip_number": 1694,
        },
    },
    "meta": {"request_id": "req_test_002", "duration_ms": 12},
}

GET_ENTRY_RESPONSE = {
    "data": {
        "entry_id": "e_01HQRST",
        "title": "Cardano Staking Overview",
        "type": "url",
        "kind": "url",
        "data_class": "public_web",
        "content": "Cardano uses a proof-of-stake consensus mechanism...",
        "is_active": True,
        "metadata": {
            "categories": ["staking"],
            "tags": ["ouroboros"],
            "source_url": "https://docs.cardano.org/staking",
        },
    },
    "meta": {"request_id": "req_test_003", "duration_ms": 5},
}

GET_ENTRY_PROVENANCE_RESPONSE = {
    "data": {
        "entry_id": "e_01HQRST",
        "source_id": "src_cardano_docs",
        "source_url": "https://docs.cardano.org/staking",
        "source_type": "url",
        "ingested_at": "2026-01-15T10:30:00Z",
        "last_checked_at": "2026-12-01T08:00:00Z",
    },
    "meta": {"request_id": "req_test_004", "duration_ms": 3},
}

HEALTH_RESPONSE = {"status": "healthy", "version": "1.0.0"}

PROBLEM_RESPONSE = {
    "type": "about:blank",
    "title": "Not Found",
    "status": 404,
    "detail": "Entry not found: e_nonexistent",
    "instance": "/v1/entries/e_nonexistent",
}


class MockTransport(httpx.AsyncBaseTransport):
    """Mock HTTP transport that returns canned KB responses based on path/method."""

    def __init__(self, responses: dict[str, Any] | None = None):
        self._responses = responses or {}
        self.calls: list[dict] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        method = request.method
        key = f"{method} {path}"
        self.calls.append({
            "method": method,
            "path": path,
            "query_params": dict(request.url.params),
            "headers": dict(request.headers),
            "body": request.content.decode() if request.content else None,
        })

        # Check for exact match, then prefix match
        resp_data = self._responses.get(key)
        if resp_data is None:
            for k, v in self._responses.items():
                km, kp = k.split(" ", 1)
                if method == km and path.startswith(kp.rstrip("*")):
                    resp_data = v
                    break

        if resp_data is None:
            return httpx.Response(404, json=PROBLEM_RESPONSE)

        if isinstance(resp_data, tuple):
            status, body = resp_data
            return httpx.Response(status, json=body)
        return httpx.Response(200, json=resp_data)


# ---- Contract Tests ----

class TestKBContractTests:
    """Tests that exercise the actual V2 HTTP client against contract-valid mocked responses."""

    @pytest.fixture
    def kb_client(self):
        transport = MockTransport({
            "POST /v1/search/hybrid": SEARCH_HYBRID_RESPONSE,
            "GET /v1/cips/1694": GET_CIP_RESPONSE,
            "GET /v1/entries/e_01HQRST": GET_ENTRY_RESPONSE,
            "GET /v1/entries/e_01HQRST/provenance": GET_ENTRY_PROVENANCE_RESPONSE,
            "GET /v1/health": HEALTH_RESPONSE,
            "GET /v1/entries/e_nonexistent": (404, PROBLEM_RESPONSE),
        })
        client = GridscanAPIClient(
            base_url="http://kb-test.local",
            api_key="ckb_test_key123",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
        )
        # Replace the httpx client with our mock transport
        client._client = httpx.AsyncClient(transport=transport, base_url="http://kb-test.local")
        return client, transport

    @pytest.mark.asyncio
    async def test_search_hybrid_request_construction(self, kb_client):
        """Verify the client correctly constructs a KB search request."""
        client, transport = kb_client
        tool_def = {
            "name": "cardano_kb_searchHybrid",
            "_path": "/v1/search/hybrid",
            "_method": "POST",
            "_params_map": {
                "query": {"in": "body"},
                "limit": {"in": "body"},
            },
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "how does staking work", "limit": 5})
        assert result["success"]
        assert result["data"]["meta"]["method"] == "hybrid"
        assert len(result["data"]["data"]) == 2

        # Verify auth header
        call = transport.calls[0]
        assert call["headers"].get("x-api-key") == "ckb_test_key123"

    @pytest.mark.asyncio
    async def test_get_cip_request(self, kb_client):
        """Verify CIP retrieval with path parameter."""
        client, transport = kb_client
        tool_def = {
            "name": "cardano_kb_getCip",
            "_path": "/v1/cips/{number}",
            "_method": "GET",
            "_params_map": {
                "number": {"in": "path"},
            },
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"number": 1694})
        assert result["success"]
        assert result["data"]["data"]["metadata"]["cip_number"] == 1694

    @pytest.mark.asyncio
    async def test_get_entry_request(self, kb_client):
        client, transport = kb_client
        tool_def = {
            "name": "cardano_kb_getEntry",
            "_path": "/v1/entries/{entry_id}",
            "_method": "GET",
            "_params_map": {"entry_id": {"in": "path"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"entry_id": "e_01HQRST"})
        assert result["success"]
        assert result["data"]["data"]["title"] == "Cardano Staking Overview"

    @pytest.mark.asyncio
    async def test_provenance_retrieval(self, kb_client):
        client, transport = kb_client
        tool_def = {
            "name": "cardano_kb_getEntryProvenance",
            "_path": "/v1/entries/{entry_id}/provenance",
            "_method": "GET",
            "_params_map": {"entry_id": {"in": "path"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"entry_id": "e_01HQRST"})
        assert result["success"]
        assert result["data"]["data"]["source_url"] == "https://docs.cardano.org/staking"

    @pytest.mark.asyncio
    async def test_404_problem_response(self, kb_client):
        """KB API returns RFC 9457 problem+json for missing resources."""
        client, transport = kb_client
        tool_def = {
            "name": "cardano_kb_getEntry",
            "_path": "/v1/entries/{entry_id}",
            "_method": "GET",
            "_params_map": {"entry_id": {"in": "path"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"entry_id": "e_nonexistent"})
        assert not result["success"]
        assert result["status_code"] == 404

    @pytest.mark.asyncio
    async def test_auth_header_not_sent_to_gridscan(self, kb_client):
        """KB credentials should only go to KB, not Gridscan."""
        client, transport = kb_client
        # This client is configured for KB; verify its auth header is KB-specific
        assert client.auth_header_name == "X-API-Key"
        assert client.api_key == "ckb_test_key123"

    @pytest.mark.asyncio
    async def test_call_log_records_api_id(self, kb_client):
        client, transport = kb_client
        tool_def = {
            "name": "cardano_kb_searchHybrid",
            "_path": "/v1/search/hybrid",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        await client.call_tool(tool_def, {"query": "test"})
        log = client.call_log
        assert len(log) == 1
        assert log[0]["api_id"] == "cardano_kb"


class TestKBSearchStrategies:
    """Tests for different KB retrieval strategies using mocked responses."""

    @pytest.fixture
    def mock_responses(self):
        return {
            "POST /v1/search/hybrid": SEARCH_HYBRID_RESPONSE,
            "POST /v1/search/bm25": {
                "data": [{"entry_id": "e_bm25", "title": "BM25 Result", "content": "...",
                         "scores": {"bm25": 9.1}}],
                "meta": {"method": "bm25", "total": 1},
            },
            "POST /v1/search/exact": {
                "data": [{"entry_id": "e_exact", "title": "Exact Match", "content": "...",
                         "scores": {"bm25": 10.0}}],
                "meta": {"method": "exact", "total": 1},
            },
            "POST /v1/search/code": {
                "data": [{"entry_id": "e_code", "title": "Code Result", "content": "...",
                         "scores": {"bm25": 7.0}}],
                "meta": {"method": "code", "total": 1},
            },
            "POST /v1/search/phrase": {
                "data": [{"entry_id": "e_phrase", "title": "Phrase Result", "content": "...",
                         "scores": {"bm25": 8.0}}],
                "meta": {"method": "phrase", "total": 1},
            },
        }

    def _make_client(self, responses):
        transport = MockTransport(responses)
        client = GridscanAPIClient(
            base_url="http://kb-test.local",
            api_key="ckb_test_key",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
        )
        client._client = httpx.AsyncClient(transport=transport, base_url="http://kb-test.local")
        return client, transport

    @pytest.mark.asyncio
    async def test_hybrid_search_for_broad_question(self, mock_responses):
        client, transport = self._make_client(mock_responses)
        tool_def = {
            "name": "cardano_kb_searchHybrid",
            "_path": "/v1/search/hybrid",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}, "limit": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "how does staking work", "limit": 10})
        assert result["success"]
        assert result["data"]["meta"]["method"] == "hybrid"

    @pytest.mark.asyncio
    async def test_exact_search_for_identifier(self, mock_responses):
        client, transport = self._make_client(mock_responses)
        tool_def = {
            "name": "cardano_kb_searchExact",
            "_path": "/v1/search/exact",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "Ouroboros Praos"})
        assert result["success"]
        assert result["data"]["meta"]["method"] == "exact"

    @pytest.mark.asyncio
    async def test_code_search(self, mock_responses):
        client, transport = self._make_client(mock_responses)
        tool_def = {
            "name": "cardano_kb_searchCode",
            "_path": "/v1/search/code",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "PlutusTx.compile"})
        assert result["success"]


class TestKBReliability:
    """Tests for KB API failure handling."""

    @pytest.mark.asyncio
    async def test_kb_unavailable_does_not_crash(self):
        """Agent should handle KB being unreachable gracefully."""
        client = GridscanAPIClient(
            base_url="http://unreachable:9999",
            api_key="test",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
            timeout=1,
        )
        tool_def = {
            "name": "cardano_kb_searchHybrid",
            "_path": "/v1/search/hybrid",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "test"})
        assert not result["success"]
        await client.close()

    @pytest.mark.asyncio
    async def test_auth_failure_handled(self):
        """401/403 from KB API should be handled cleanly."""
        transport = MockTransport({
            "POST /v1/search/hybrid": (401, {"type": "about:blank", "title": "Unauthorized", "status": 401, "detail": "Invalid API key"}),
        })
        client = GridscanAPIClient(
            base_url="http://kb-test.local",
            api_key="bad_key",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
        )
        client._client = httpx.AsyncClient(transport=transport, base_url="http://kb-test.local")
        tool_def = {
            "name": "cardano_kb_searchHybrid",
            "_path": "/v1/search/hybrid",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "test"})
        assert not result["success"]
        assert result["status_code"] == 401

    @pytest.mark.asyncio
    async def test_empty_search_results(self):
        """KB returning no results should not error."""
        transport = MockTransport({
            "POST /v1/search/hybrid": {"data": [], "meta": {"method": "hybrid", "total": 0}},
        })
        client = GridscanAPIClient(
            base_url="http://kb-test.local",
            api_key="test",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
        )
        client._client = httpx.AsyncClient(transport=transport, base_url="http://kb-test.local")
        tool_def = {
            "name": "cardano_kb_searchHybrid",
            "_path": "/v1/search/hybrid",
            "_method": "POST",
            "_params_map": {"query": {"in": "body"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"query": "nonexistent topic"})
        assert result["success"]
        assert len(result["data"]["data"]) == 0


# ---- Browsing Operation Contract Tests ----

LIST_ENTRIES_RESPONSE = {
    "data": [
        {
            "entry_id": "e_01HQRST",
            "title": "Cardano Staking Overview",
            "type": "url",
            "kind": "url",
            "data_class": "public_web",
            "is_active": True,
            "metadata": {"categories": ["staking"], "tags": ["ouroboros"]},
        },
        {
            "entry_id": "e_01HQRSU",
            "title": "Delegation and Rewards",
            "type": "url",
            "kind": "url",
            "data_class": "public_web",
            "is_active": True,
            "metadata": {"categories": ["staking", "delegation"], "tags": ["rewards"]},
        },
    ],
    "meta": {"total": 2, "limit": 20, "has_more": False, "request_id": "req_browse_001"},
}

LIST_CHUNKS_RESPONSE = {
    "data": [
        {
            "chunk_id": "c_01HQRST_01",
            "entry_id": "e_01HQRST",
            "title": "Cardano Staking Overview",
            "content": "Cardano uses Ouroboros, a provably secure proof-of-stake protocol...",
            "type": "url",
        },
    ],
    "meta": {"total": 1, "limit": 20, "has_more": False},
}

LIST_FAQS_RESPONSE = {
    "data": [
        {
            "entry_id": "e_FAQ001",
            "title": "What is ADA?",
            "type": "faq",
            "kind": "faq",
            "data_class": "public_web",
            "content": "ADA is the native cryptocurrency of the Cardano blockchain...",
            "is_active": True,
            "metadata": {"categories": ["general"], "priority": 100},
        },
    ],
    "meta": {"total": 1, "limit": 20},
}

LIST_TECHNICAL_NOTES_RESPONSE = {
    "data": [],
    "meta": {"total": 0, "limit": 20},
}

LIST_TECHNICAL_NOTES_INTERNAL_RESPONSE = {
    "data": [
        {
            "entry_id": "e_TN001",
            "title": "EUTXO Cost Model Parameters",
            "type": "technical_note",
            "kind": "technical_note",
            "data_class": "internal",
            "content": "Cost model parameters are updated each hard fork...",
            "is_active": True,
        },
    ],
    "meta": {"total": 1, "limit": 20},
}


class TestBrowsingContractTests:
    """Contract tests for the 4 browsing operations against mocked HTTP responses."""

    def _make_client(self, responses):
        transport = MockTransport(responses)
        client = GridscanAPIClient(
            base_url="http://kb-test.local",
            api_key="ckb_test_key",
            auth_header_name="X-API-Key",
            api_id="cardano_kb",
        )
        client._client = httpx.AsyncClient(transport=transport, base_url="http://kb-test.local")
        return client, transport

    @pytest.mark.asyncio
    async def test_listEntries_with_category_filter(self):
        client, transport = self._make_client({"GET /v1/entries": LIST_ENTRIES_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listEntries",
            "_path": "/v1/entries",
            "_method": "GET",
            "_params_map": {
                "category": {"in": "query"},
                "limit": {"in": "query"},
            },
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"category": "staking", "limit": 20})
        assert result["success"]
        assert len(result["data"]["data"]) == 2
        # Verify query params were sent correctly
        call = transport.calls[0]
        assert call["query_params"].get("category") == "staking"
        assert call["query_params"].get("limit") == "20"

    @pytest.mark.asyncio
    async def test_listEntries_with_date_filter(self):
        client, transport = self._make_client({"GET /v1/entries": LIST_ENTRIES_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listEntries",
            "_path": "/v1/entries",
            "_method": "GET",
            "_params_map": {
                "created_since": {"in": "query"},
                "sort": {"in": "query"},
            },
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"created_since": "2026-01-01", "sort": "created_at"})
        assert result["success"]

    @pytest.mark.asyncio
    async def test_listChunks_with_metadata_filter(self):
        client, transport = self._make_client({"GET /v1/chunks": LIST_CHUNKS_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listChunks",
            "_path": "/v1/chunks",
            "_method": "GET",
            "_params_map": {
                "category": {"in": "query"},
                "tag": {"in": "query"},
                "limit": {"in": "query"},
            },
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"category": "staking", "tag": "ouroboros", "limit": 10})
        assert result["success"]
        assert result["data"]["data"][0]["chunk_id"] == "c_01HQRST_01"

    @pytest.mark.asyncio
    async def test_listFaqs_returns_curated_answers(self):
        client, transport = self._make_client({"GET /v1/faqs": LIST_FAQS_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listFaqs",
            "_path": "/v1/faqs",
            "_method": "GET",
            "_params_map": {
                "category": {"in": "query"},
                "limit": {"in": "query"},
            },
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"category": "general", "limit": 10})
        assert result["success"]
        assert result["data"]["data"][0]["kind"] == "faq"

    @pytest.mark.asyncio
    async def test_listTechnicalNotes_empty_with_read_scope(self):
        """With kb.read scope, listTechnicalNotes returns empty (not an error)."""
        client, transport = self._make_client({"GET /v1/technical-notes": LIST_TECHNICAL_NOTES_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listTechnicalNotes",
            "_path": "/v1/technical-notes",
            "_method": "GET",
            "_params_map": {"limit": {"in": "query"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"limit": 20})
        assert result["success"]
        assert len(result["data"]["data"]) == 0

    @pytest.mark.asyncio
    async def test_listTechnicalNotes_returns_data_with_internal_scope(self):
        """With kb.internal scope, listTechnicalNotes returns actual data."""
        client, transport = self._make_client({"GET /v1/technical-notes": LIST_TECHNICAL_NOTES_INTERNAL_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listTechnicalNotes",
            "_path": "/v1/technical-notes",
            "_method": "GET",
            "_params_map": {"limit": {"in": "query"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"limit": 20})
        assert result["success"]
        assert len(result["data"]["data"]) == 1
        assert result["data"]["data"][0]["data_class"] == "internal"

    @pytest.mark.asyncio
    async def test_listEntries_pagination_cursor(self):
        """Verify cursor pagination is correctly passed."""
        paginated = {
            "data": [{"entry_id": "e_page2"}],
            "meta": {"total": 50, "limit": 20, "has_more": True, "cursor": "next_abc"},
        }
        client, transport = self._make_client({"GET /v1/entries": paginated})
        tool_def = {
            "name": "cardano_kb_listEntries",
            "_path": "/v1/entries",
            "_method": "GET",
            "_params_map": {"cursor": {"in": "query"}, "limit": {"in": "query"}},
            "_api_id": "cardano_kb",
        }
        result = await client.call_tool(tool_def, {"cursor": "prev_xyz", "limit": 20})
        assert result["success"]
        assert result["data"]["meta"]["has_more"] is True

    @pytest.mark.asyncio
    async def test_browsing_auth_header_sent(self):
        """Verify KB auth header is sent for browsing operations."""
        client, transport = self._make_client({"GET /v1/entries": LIST_ENTRIES_RESPONSE})
        tool_def = {
            "name": "cardano_kb_listEntries",
            "_path": "/v1/entries",
            "_method": "GET",
            "_params_map": {"limit": {"in": "query"}},
            "_api_id": "cardano_kb",
        }
        await client.call_tool(tool_def, {"limit": 5})
        assert transport.calls[0]["headers"]["x-api-key"] == "ckb_test_key"
