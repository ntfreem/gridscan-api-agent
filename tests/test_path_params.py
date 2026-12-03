"""Path parameter values can't change which Gridscan endpoint is called.

Values the model passes for path parameters were pasted into the URL as-is, so "../signup" called
/api/signup/... and "x#frag" cut the rest of the path off. A missing path parameter sent a literal
"{stake_address}" to the API."""
import asyncio
import os
import sys

import httpx
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.api_client import GridscanAPIClient  # noqa: E402

TOOL = {"name": "account_rewards", "_path": "/api/accounts/{stake_address}/rewards", "_method": "GET",
        "_params_map": {"stake_address": {"in": "path"}, "page": {"in": "query"}}}


def _call(arguments, tool=TOOL):
    sent = []

    def handler(request):
        sent.append(request.url.raw_path.decode())
        return httpx.Response(200, json={"ok": True})

    async def run():
        api = GridscanAPIClient(base_url="https://gridscan.test")
        await api._client.aclose()
        api._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        result = await api.call_tool(tool, arguments)
        await api.close()
        return result, sent, api.call_log

    return asyncio.run(run())


def test_normal_identifier_is_unchanged():
    result, sent, _ = _call({"stake_address": "stake1u9abc", "page": 2})
    assert result["success"] and sent == ["/api/accounts/stake1u9abc/rewards?page=2"]


@pytest.mark.parametrize("value, path", [
    ("../signup", "/api/accounts/..%2Fsignup/rewards"),
    ("a/b", "/api/accounts/a%2Fb/rewards"),
    ("x?admin=1", "/api/accounts/x%3Fadmin%3D1/rewards"),
    ("x#frag", "/api/accounts/x%23frag/rewards"),
    ("%2e%2e", "/api/accounts/%252e%252e/rewards"),
])
def test_value_stays_inside_its_path_segment(value, path):
    result, sent, _ = _call({"stake_address": value})
    assert sent == [path]
    assert result["endpoint"] == "GET " + path.split("?")[0]


@pytest.mark.parametrize("value", ["", ".", ".."])
def test_dot_segments_and_empty_values_are_refused_without_a_call(value):
    result, sent, log = _call({"stake_address": value})
    assert sent == [] and log == []
    assert result["success"] is False and result["status_code"] == 0
    assert "Invalid value for path parameter 'stake_address'" in result["data"]


def test_missing_path_parameter_is_refused_without_a_call():
    result, sent, log = _call({"page": 1})
    assert sent == [] and log == []
    assert result["success"] is False and result["data"] == "Missing required path parameter(s): stake_address"
    assert result["endpoint"] == "GET /api/accounts/{stake_address}/rewards"
