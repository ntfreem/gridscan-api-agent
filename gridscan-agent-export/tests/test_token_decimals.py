"""Raw token quantities get a converted amount when the decimals are known, so the model never guesses.

Reproduces a live run: 46,832,755,610 raw NIGHT units (46,832.755610 NIGHT; NIGHT has 6 decimals in
the Cardano Token Registry) were described as "about 46.83 billion"; the API's asset metadata is null."""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent.agent import GridscanAgent  # noqa: E402
from gridscan_agent.config import SYSTEM_PROMPT  # noqa: E402

NIGHT = "0691b2fecca1ac4f53cb6dfb00b7013e561d1f34403b957cbb5af1fa4e49474854"
OTHER = "f0ff48bbb7bbe9d59a40f1ce90e9e9d0ff5002ec48f232b49ca0fb9a736b7977"
ADDRESS = {"address": "addr1q8w9", "amount": [{"unit": "lovelace", "quantity": "3529890"},
                                              {"unit": NIGHT, "quantity": "140498266830"},
                                              {"unit": OTHER, "quantity": "5"}]}
UTXOS = {"hash": "ab02", "outputs": [{"address": "addr1q8w9", "amount": [{"unit": NIGHT, "quantity": "46832755610"}]}]}
ASSET = {"asset": NIGHT, "policy_id": NIGHT[:56], "quantity": "24000000000000000", "metadata": None}
REGISTERED = {"asset": OTHER, "quantity": "1234567", "metadata": {"name": "Hosky", "ticker": "HOSKY", "decimals": 0}}


class FakeAPI:
    def __init__(self, data):
        self.data = data

    async def call_tool(self, tool_def, arguments):
        return {"success": True, "status_code": 200, "data": self.data}


def test_known_assets_get_converted_amounts():
    out = GridscanAgent._with_amounts(ADDRESS)["amount"]
    assert out[0]["quantity_display"] == "3.529890 ADA"
    assert (out[1]["quantity_display"], out[1]["asset_ticker"], out[1]["asset_decimals"]) == \
        ("140,498.266830 NIGHT", "NIGHT", 6)
    assert "quantity_display" not in out[2]  # decimals unknown: left raw, never guessed
    nested = GridscanAgent._with_amounts(UTXOS)["outputs"][0]["amount"][0]
    assert nested["quantity_display"] == "46,832.755610 NIGHT"


def test_asset_summary_total_supply_and_registry_metadata():
    assert GridscanAgent._with_amounts(ASSET)["quantity_display"] == "24,000,000,000.000000 NIGHT"
    registered = GridscanAgent._with_amounts(REGISTERED)
    assert (registered["quantity_display"], registered["asset_decimals"]) == ("1,234,567 HOSKY", 0)


def test_display_handles_negatives_and_small_amounts():
    assert GridscanAgent._display(-1176630, 6, "ADA") == "-1.176630 ADA"
    assert GridscanAgent._display(5, 6, "NIGHT") == "0.000005 NIGHT"


def test_model_sees_amounts_but_raw_payload_is_unchanged():
    a = GridscanAgent(anthropic_api_key="test", gridscan_api_key="test")
    a._api, a._tool_map = FakeAPI(ADDRESS), {"address": {"name": "address"}}
    text, payload, _ = asyncio.run(a._execute_tool("address", {}))
    assert json.loads(text)["amount"][1]["quantity_display"] == "140,498.266830 NIGHT"
    assert payload == ADDRESS and "quantity_display" not in payload["amount"][1]


def test_prompt_forbids_guessing_decimals():
    assert "never\n    assume or guess decimals" in SYSTEM_PROMPT
