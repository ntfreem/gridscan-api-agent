"""GridScan answers 404 for a valid address it has no record of (never used). That's an answer, not an error:
the model is told the address has no transaction history, and that its redemption schedule can still be checked."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.config import MIDNIGHT_INSTRUCTIONS  # noqa: E402
from gridscan_agent.identifiers import bech32_encode  # noqa: E402

ADDR = bech32_encode("addr", bytes([0x01]) + bytes(range(1, 57)))
STAKE = bech32_encode("stake", bytes([0xE1]) + bytes(range(1, 29)))
NOT_FOUND = {"success": False, "status_code": 404, "endpoint": "GET /x", "duration_ms": 5,
             "data": {"status_code": 404, "error": "Not Found", "message": "The requested component has not been found."}}


class _Client:
    async def call_tool(self, tool, args):
        return dict(NOT_FOUND)


class _Reg:
    def resolve_tool(self, name):
        return _Client(), None


def _agent(tools):
    from gridscan_agent.agent import GridscanAgent
    a = GridscanAgent.__new__(GridscanAgent)
    a._tool_map = {t["name"]: t for t in tools}
    a._v2_mode = True
    a._registry = _Reg()
    return a


def _run(name, args, api_id="gridscan"):
    a = _agent([{"name": name, "_api_id": api_id}])
    return asyncio.run(a._execute_tool(name, args))


def test_an_unused_address_is_no_history_not_an_error():
    text, payload, call = _run("gridscan_address_transactions", {"address": ADDR})
    assert payload["no_history"] and payload["address"] == ADDR and payload["transactions"] == 0
    assert "no transaction history" in payload["message"] and "midnight_getThawSchedule" in payload["message"]
    assert "valid Cardano payment address" in payload["message"]
    assert call["success"] and call["no_history"] and call["status_code"] == 404
    assert "Not Found" not in text


def test_an_unused_stake_address_too():
    _, payload, call = _run("gridscan_account_summary", {"stake_address": STAKE})
    assert payload["no_history"] and "stake (reward) address" in payload["message"] and call["no_history"]


def test_other_404s_stay_errors():
    for args in ({"address": ADDR[:-1] + ("q" if ADDR[-1] != "q" else "p")},   # mistyped: not a valid address
                 {"hash": "ab" * 32}):                                         # an unknown transaction
        _, payload, call = _run("gridscan_x", args)
        assert payload.get("error") and not call["success"] and "no_history" not in call
    _, payload, call = _run("midnight_getThawSchedule", {"address": ADDR}, api_id="midnight")
    assert payload.get("error") and "no_history" not in call                  # only GridScan's 404 means unused


def test_the_model_checks_the_schedule_for_unused_addresses():
    assert "no_history" in MIDNIGHT_INSTRUCTIONS
