"""Unix times in API results get a ready-made UTC date, so the model never converts them itself.

Reproduces a live run: for an address's transactions, block_time 1787597825 (2026-08-24) was
reported as 2025-07-23, and a second run of the same question gave different wrong dates."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.agent import GridscanAgent  # noqa: E402
from gridscan_agent.config import SYSTEM_PROMPT  # noqa: E402

TXS = [{"tx_hash": "c1df20f8e4bd65e8c6e47cc7255b08a71c7555aeb5b71403a0c5284c98a1f6a0", "block_time": 1787597825,
        "block_height": 12345678},
       {"tx_hash": "f5d52f966a6a9ec161d6a13a1eaf2a17cf6d0c8d11fc7b132f728df950e95421", "block_time": "1755805473"}]
EPOCH = {"epoch": 600, "start_time": 1787000000, "end_time": 1787432000, "time": 1787000000,
         "first_block_time": None, "active_stake": 21000000000000000, "fees": 1787597825, "slot_time": True}


class FakeAPI:
    def __init__(self, data):
        self.data = data

    async def call_tool(self, tool_def, arguments):
        return {"success": True, "status_code": 200, "data": self.data}


def _agent(data):
    a = GridscanAgent(anthropic_api_key="test", gridscan_api_key="test")
    a._api = FakeAPI(data)
    a._tool_map = {"address_txs": {"name": "address_txs"}}
    return a


def test_block_times_get_utc_dates():
    out = GridscanAgent._with_utc_times(TXS)
    assert out[0]["block_time_utc"] == "2026-08-24 18:57:05 UTC"
    assert out[1]["block_time_utc"] == "2025-08-21 19:44:33 UTC"  # numeric strings too
    assert "block_height_utc" not in out[0]


def test_only_time_fields_holding_unix_seconds():
    out = GridscanAgent._with_utc_times({"epochs": [EPOCH]})["epochs"][0]
    assert out["start_time_utc"] == "2026-08-17 20:53:20 UTC" and out["end_time_utc"] == "2026-08-22 20:53:20 UTC"
    assert out["time_utc"] == out["start_time_utc"]
    for key in ("first_block_time_utc", "fees_utc", "active_stake_utc", "slot_time_utc"):
        assert key not in out  # None, not a *time field, or a bool


def test_model_sees_dates_but_raw_payload_is_unchanged():
    text, payload, _ = asyncio.run(_agent(TXS).execute_tool_for_test("address_txs", {}))
    seen = json.loads(text)
    assert seen[0]["block_time_utc"] == "2026-08-24 18:57:05 UTC" and seen[0]["block_time"] == 1787597825
    assert payload == TXS and "block_time_utc" not in payload[0]


def test_prompt_forbids_converting_timestamps():
    assert "Never convert a Unix timestamp to a date yourself" in SYSTEM_PROMPT


# _execute_tool is private; call it through a tiny shim so the test reads clearly.
GridscanAgent.execute_tool_for_test = lambda self, name, args: self._execute_tool(name, args)
