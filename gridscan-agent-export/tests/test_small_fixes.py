"""Three small fixes.

1. A non-integer X-RateLimit-Remaining header raised inside the request handler, so a good response
   was reported as "Request failed".
2. Endpoint counts were hard-coded (89 in analytics, 90 in the system prompt); they now come from the
   tools actually loaded. The empty analytics response also lacked most of its fields.
3. Every 64-hex value was remembered as a tx hash, including block hashes, so "that transaction"
   could point at a block and the model would call a tx endpoint with a block hash."""
import asyncio
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent import GridscanAgent  # noqa: E402
from gridscan_agent.api_client import GridscanAPIClient  # noqa: E402
from gridscan_agent.context import ConversationContext  # noqa: E402
from gridscan_agent.test_server import ANALYTICS_HTML  # noqa: E402

BLOCK = "9cda6f071820b53cbea5739fdbe19766b06178da96fb6f20dd3c2c789b558065"
PREV = "1111111111111111111111111111111111111111111111111111111111111111"
TX = "43ab5bc9d00e7c3f2b8e6a1f5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e0f97d6192b"
TOOL = {"name": "block_latest", "_path": "/api/blocks/latest", "_method": "GET", "_params_map": {}}


def _call_with_header(value):
    def handler(request):
        headers = {} if value is None else {"X-RateLimit-Remaining": value}
        return httpx.Response(200, json={"ok": True}, headers=headers)

    async def run():
        api = GridscanAPIClient(base_url="https://gridscan.test")
        await api._client.aclose()
        api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        result = await api.call_tool(TOOL, {})
        await api.close()
        return result

    return asyncio.run(run())


@pytest.mark.parametrize("value", ["abc", "10.5", "", " ", "-1"])
def test_odd_rate_limit_header_does_not_fail_a_good_response(value):
    result = _call_with_header(value)
    assert result["success"] is True and result["data"] == {"ok": True}
    assert "rate_limit_remaining" not in result


def test_integer_rate_limit_header_is_kept():
    assert _call_with_header(" 42 ")["rate_limit_remaining"] == 42
    assert "rate_limit_remaining" not in _call_with_header(None)


def test_analytics_count_the_tools_actually_loaded():
    agent = GridscanAgent(anthropic_api_key="t", gridscan_api_key="t")
    agent._tools = [{"name": n} for n in ("a", "b", "c", "d")]
    stats = agent.api_analytics
    assert stats["total_endpoints_available"] == 4 and stats["coverage_pct"] == 0
    # The empty response has the same fields as a populated one (the page reads all of them).
    for key in ("total_calls", "total_errors", "error_rate", "avg_duration_ms", "unique_endpoints_used",
                "total_endpoints_available", "coverage_pct", "endpoints"):
        assert key in stats
    assert "of 89 endpoints" not in ANALYTICS_HTML and "total_endpoints_available" in ANALYTICS_HTML


def test_block_hash_argument_is_remembered_as_a_block():
    ctx = ConversationContext()
    ctx.remember_api_result("s", "block_by_id_api_blocks_hash_or_number", {"hash_or_number": BLOCK}, {"hash": BLOCK})
    mem = ctx.get_memory("s")
    assert mem.block_hashes == [BLOCK] and mem.tx_hashes == []
    assert (mem.last_entity_type, mem.last_entity_value) == ("block_hash", BLOCK)


def test_tx_hash_argument_is_remembered_as_a_tx():
    ctx = ConversationContext()
    ctx.remember_api_result("s", "tx_info_api_txs_hash", {"hash": TX}, {"hash": TX, "block": BLOCK})
    mem = ctx.get_memory("s")
    assert mem.tx_hashes == [TX] and mem.block_hashes == []


@pytest.mark.parametrize("text, kind", [
    (f"show me block {BLOCK}", "block_hashes"),
    (f"what's in block hash: `{BLOCK}`?", "block_hashes"),
    (f"show me transaction {BLOCK}", "tx_hashes"),
    (f"look up {BLOCK}", "tx_hashes"),
])
def test_user_text_uses_the_word_before_the_hash(text, kind):
    ctx = ConversationContext()
    ctx.add_user_message("s", text)
    mem = ctx.get_memory("s")
    assert getattr(mem, kind) == [BLOCK]
    assert getattr(mem, "tx_hashes" if kind == "block_hashes" else "block_hashes") == []


def test_reply_hash_from_a_block_result_is_a_block():
    ctx = ConversationContext()
    ctx.add_user_message("s", "show me the latest block")
    ctx.remember_api_result("s", "block_latest_api_blocks_latest", {}, {"hash": BLOCK, "previous_block": PREV})
    ctx.add_assistant_message("s", f"- **Hash:** `{BLOCK}`\n- **Previous:** `{PREV}`")
    mem = ctx.get_memory("s")
    assert sorted(mem.block_hashes) == sorted([BLOCK, PREV]) and mem.tx_hashes == []


def test_tx_listed_by_a_block_endpoint_stays_a_tx():
    ctx = ConversationContext()
    ctx.remember_api_result("s", "block_txs_api_blocks_hash_or_number_txs", {"hash_or_number": BLOCK}, [TX])
    ctx.add_assistant_message("s", f"The block has one transaction: `{TX}`")
    mem = ctx.get_memory("s")
    assert mem.tx_hashes == [TX] and mem.block_hashes == [BLOCK]
