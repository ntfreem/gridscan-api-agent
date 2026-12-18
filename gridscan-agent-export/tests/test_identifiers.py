"""Recognising pasted Cardano identifiers: what each one is, mistyped or cut-off values, and telling
transaction hashes from block hashes by looking them up."""
import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from gridscan_agent import access, identifiers  # noqa: E402
from gridscan_agent.context import ConversationContext  # noqa: E402
from gridscan_agent.identifiers import bech32_encode, classify, find_identifiers, note  # noqa: E402

from tests.test_caller_access import BB_KEY, H, WS, callers_file, server, sha  # noqa: E402,F401

KEY, STAKE_KEY = bytes(range(1, 29)), bytes(range(100, 128))
BASE = bech32_encode("addr", bytes([0x01]) + KEY + STAKE_KEY)             # key payment, key stake, mainnet
SCRIPT_BASE = bech32_encode("addr", bytes([0x31]) + KEY + STAKE_KEY)      # script payment, script stake
ENTERPRISE = bech32_encode("addr", bytes([0x61]) + KEY)
TESTNET = bech32_encode("addr_test", bytes([0x00]) + KEY + STAKE_KEY)
STAKE = bech32_encode("stake", bytes([0xE1]) + STAKE_KEY)
POOL = bech32_encode("pool", KEY)
DREP = bech32_encode("drep", bytes([0x22]) + KEY)
FINGERPRINT = bech32_encode("asset", bytes(range(20)))
TX = "ab" * 32
BLOCK = "cd" * 32
UNKNOWN = "ef" * 32


def _typo(value):
    last = value[-1]
    return value[:-1] + ("q" if last != "q" else "p")


@pytest.mark.parametrize("value,kind", [
    (BASE, "payment_address"), (ENTERPRISE, "payment_address"), (STAKE, "stake_address"), (POOL, "pool_id"),
    (DREP, "drep_id"), (FINGERPRINT, "asset_fingerprint"), (TX, "hash"), ("aa" * 28, "policy_id"),
    ("aa" * 28 + "4e49474854", "asset_unit"), (TX + "#3", "utxo_ref"),
    ("DdzFFzCqrhsjJx8bqP4KYDS9vh3UuYUwkhnLYzh8cR5b8rG9n7z5bQhH9VjR2yPVTmz8f2mJb8HZr1DpL4RsQqTqyZ2bA8vgaGjW7Eu", "byron_address"),
])
def test_each_kind_is_recognised(value, kind):
    ident = classify(value)
    assert ident.kind == kind and ident.valid, ident


def test_a_base_address_names_its_wallets_stake_address():
    assert classify(BASE).details["stake_address"] == STAKE
    assert classify(BASE).details["type"] == "base" and not classify(BASE).details["script"]
    assert classify(SCRIPT_BASE).details["script"] and classify(SCRIPT_BASE).details["stake_address"].startswith("stake1")
    assert "stake_address" not in classify(ENTERPRISE).details


@pytest.mark.parametrize("value", [_typo(BASE), BASE[:70], _typo(STAKE), _typo(POOL)])
def test_mistyped_or_cut_off_values_are_caught(value):
    ident = classify(value)
    assert not ident.valid and "checksum" in ident.problem


def test_testnet_and_wrong_length_values_are_not_usable():
    assert "testnet" in classify(TESTNET).problem
    assert "missing" in classify(TX[:63]).problem and "extra" in classify(TX + "a").problem
    assert not classify("ab" * 25).valid


def test_upper_case_bech32_is_read_and_mixed_case_is_refused():
    assert classify(BASE.upper()).valid and classify(BASE.upper()).value == BASE
    mixed = BASE[:10] + BASE[10:].upper()
    assert not classify(mixed).valid


def test_find_identifiers_in_a_message():
    text = f"Here's my address: {TX}, and my wallet {STAKE}. Also {TX} again ({BASE})."
    found = find_identifiers(text)
    assert [i.value for i in found] == [TX, STAKE, BASE]
    assert find_identifiers("no identifiers here, just addr1 and a short abc123") == []


def test_the_note_tells_the_model_to_correct_mix_ups():
    text = note(find_identifiers(f"my address is {STAKE} and {_typo(BASE)}"))
    assert identifiers.NOTE_HEAD in text and "stake (reward) address" in text
    assert "isn't usable" in text and "Don't look it up" in text
    assert "say in one short sentence what it actually is" in text
    assert note([]) == ""


# --- hash lookups ---------------------------------------------------------------------------------

class _Client:
    def __init__(self):
        self.calls = []

    async def call_tool(self, tool, args):
        self.calls.append((tool["_path"], dict(args)))
        value = next(iter(args.values()))
        if tool["_path"] == "/api/txs/{hash}":
            return {"success": value == TX, "status_code": 200 if value == TX else 404, "data": {}}
        return {"success": value == BLOCK, "status_code": 200 if value == BLOCK else 404, "data": {}}


class _Reg:
    def __init__(self, client):
        self.client = client

    def get_tools(self, api_id):
        return [{"name": "tx", "_path": "/api/txs/{hash}", "_method": "GET"},
                {"name": "block", "_path": "/api/blocks/{hash_or_number}", "_method": "GET"}] if api_id == "gridscan" else []

    def get_client(self, api_id):
        return self.client


def _agent():
    from gridscan_agent.agent import GridscanAgent
    a = GridscanAgent.__new__(GridscanAgent)
    a._client = _Client()
    a._registry = _Reg(a._client)
    a._v2_mode = True
    a._context = ConversationContext()
    return a


def test_a_hash_is_looked_up_to_tell_transactions_from_blocks():
    a = _agent()
    found = {i.value: i for i in asyncio.run(a.identify(f"{TX} {BLOCK} {UNKNOWN}", "s"))}
    assert found[TX].kind == "tx_hash" and found[BLOCK].kind == "block_hash"
    assert found[UNKNOWN].kind == "hash" and "no transaction or block" in found[UNKNOWN].details["lookup"]
    assert a._client.calls[:2] == [("/api/txs/{hash}", {"hash": TX}), ("/api/txs/{hash}", {"hash": BLOCK})]
    assert ("/api/blocks/{hash_or_number}", {"hash_or_number": BLOCK}) in a._client.calls


def test_a_settled_hash_is_remembered_and_filed_as_what_it_is():
    a = _agent()
    a._context.add_user_message("s", f"what is {BLOCK}")
    mem = a._context.get_memory("s")
    assert BLOCK in mem.tx_hashes                    # the message alone reads as a transaction
    asyncio.run(a.identify(BLOCK, "s"))
    assert BLOCK in mem.block_hashes and BLOCK not in mem.tx_hashes
    assert mem.last_entity_type == "block_hash"
    n = len(a._client.calls)
    assert asyncio.run(a.identify(BLOCK, "s"))[0].kind == "block_hash" and len(a._client.calls) == n


def test_no_lookups_for_a_caller_without_gridscan_or_beyond_the_limit():
    a = _agent()
    acc = access.Access("app", WS, frozenset({"org_faq"}), "k", frozenset({"cardano_kb"}))
    token = access.current.set(acc)
    try:
        assert asyncio.run(a.identify(TX))[0].kind == "hash" and not a._client.calls
    finally:
        access.current.reset(token)
    many = " ".join(f"{i:02x}" * 32 for i in range(5))
    found = asyncio.run(a.identify(many))
    assert sum("not looked up" in i.details.get("lookup", "") for i in found) == 2


def test_a_lookup_failure_never_breaks_the_answer():
    a = _agent()

    async def boom(tool, args):
        raise RuntimeError("down")
    a._client.call_tool = boom
    assert asyncio.run(a._identifier_note("s", TX)).count("not looked up") == 1


# --- endpoint -------------------------------------------------------------------------------------

def test_identify_endpoint(server, monkeypatch):
    srv, c = server
    a = _agent()
    monkeypatch.setattr(srv._agent, "_initialized", True)
    monkeypatch.setattr(srv._agent, "identify", a.identify)
    r = c.post("/api/identify", json={"text": f"is {TX} my address? {STAKE}"}, headers=H(BB_KEY))
    assert r.status_code == 200, r.text
    kinds = [(i["value"], i["kind"], i["valid"]) for i in r.json()["identifiers"]]
    assert kinds == [(TX, "tx_hash", True), (STAKE, "stake_address", True)]
    assert c.post("/api/identify", json={"text": "x"}, headers={"X-API-Key": "wrong"}).status_code == 401
    assert c.post("/api/identify", json={"text": "x" * 5000}, headers=H(BB_KEY)).status_code == 422
