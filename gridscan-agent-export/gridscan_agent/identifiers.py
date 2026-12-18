"""Recognise the Cardano identifiers people paste, and say what each one really is.

People mix these up: a transaction hash sent as "my address", a stake address called a transaction,
a block hash taken for a transaction. Prefixes and checksums say what most of them are (and catch a
mistyped or cut-off value) without any API call. Transaction and block hashes are both 64 hex
characters, so only a lookup can tell them apart: the agent does that (see agent.identify).
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from typing import Optional

_CHARSET = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"
_GEN = (0x3B6A57B2, 0x26508E6D, 0x1EA119FA, 0x3D4233DD, 0x2A1462B3)
_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

# Bech32 prefixes Cardano uses, testnet ones included so they can be named as such.
_HRPS = ("addr_test", "stake_test", "drep_script", "addr", "stake", "pool", "drep", "asset")
TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])("
    r"(?:addr_test|stake_test|drep_script|addr|stake|pool|drep|asset)1[0-9A-Za-z]{6,}"
    r"|(?:Ae2|DdzFF)[1-9A-HJ-NP-Za-km-z]{40,}"
    r"|[0-9A-Fa-f]{40,}(?:#\d{1,4})?"
    r")(?![A-Za-z0-9_])")

LABELS = {
    "payment_address": "a Cardano payment address",
    "byron_address": "a Byron-era (legacy) Cardano payment address",
    "stake_address": "a stake (reward) address, which stands for a whole wallet",
    "pool_id": "a stake pool ID",
    "drep_id": "a DRep ID",
    "asset_fingerprint": "an asset fingerprint",
    "policy_id": "a 56-character hex ID (usually a token policy ID; pool IDs and key hashes in hex look the same)",
    "asset_unit": "an asset unit (a token's policy ID followed by its hex name)",
    "hash": "a 64-character hash (a transaction or a block hash: they look the same)",
    "tx_hash": "a transaction hash",
    "block_hash": "a block hash",
    "utxo_ref": "a transaction output reference (transaction hash#output index)",
    "unknown": "something that looks like a Cardano identifier but isn't a valid one",
}


@dataclass
class Identifier:
    value: str                  # as found (an all-uppercase bech32 value is lowered)
    kind: str                   # a LABELS key
    valid: bool = True          # False: mistyped, cut off or not a mainnet value
    problem: str = ""           # what's wrong, in plain words, when not valid
    details: dict = field(default_factory=dict)

    @property
    def label(self) -> str:
        return LABELS.get(self.kind, self.kind)

    def to_dict(self) -> dict:
        return {**asdict(self), "label": self.label}


def _polymod(values) -> int:
    chk = 1
    for v in values:
        top = chk >> 25
        chk = (chk & 0x1FFFFFF) << 5 ^ v
        for i in range(5):
            chk ^= _GEN[i] if (top >> i) & 1 else 0
    return chk


def _hrp_expand(hrp: str) -> list:
    return [ord(x) >> 5 for x in hrp] + [0] + [ord(x) & 31 for x in hrp]


def _convert(data, frm: int, to: int, pad: bool) -> Optional[list]:
    acc = bits = 0
    out = []
    for v in data:
        acc = (acc << frm) | v
        bits += frm
        while bits >= to:
            bits -= to
            out.append((acc >> bits) & ((1 << to) - 1))
    if pad and bits:
        out.append((acc << (to - bits)) & ((1 << to) - 1))
    elif not pad and (bits >= frm or (acc << (to - bits)) & ((1 << to) - 1)):
        return None
    return out


def bech32_decode(value: str) -> tuple:
    """(hrp, payload bytes) for a valid bech32 string, or (hrp, None) when its checksum fails."""
    hrp, _, data = value.rpartition("1")
    if not hrp or len(data) < 7 or any(ch not in _CHARSET for ch in data):
        return hrp, None
    values = [_CHARSET.index(ch) for ch in data]
    if _polymod(_hrp_expand(hrp) + values) != 1:
        return hrp, None
    raw = _convert(values[:-6], 5, 8, False)
    return hrp, (bytes(raw) if raw is not None else None)


def bech32_encode(hrp: str, payload: bytes) -> str:
    data = _convert(payload, 8, 5, True)
    checksum = _polymod(_hrp_expand(hrp) + data + [0] * 6) ^ 1
    return hrp + "1" + "".join(_CHARSET[d] for d in data + [(checksum >> 5 * (5 - i)) & 31 for i in range(6)])


_BAD_CHECKSUM = ("its checksum doesn't match, so a character is wrong or missing, or it was cut off; "
                 "ask for it to be copied again in full")


def _address(value: str, payload: bytes, testnet: bool) -> Identifier:
    header = payload[0]
    kind_bits, network = header >> 4, header & 0x0F
    sizes = {**{t: 57 for t in range(4)}, 6: 29, 7: 29}
    if kind_bits > 7 or (kind_bits in sizes and sizes[kind_bits] != len(payload)) \
            or (kind_bits in (4, 5) and len(payload) < 30):
        return Identifier(value, "payment_address", False, "it isn't a well-formed address")
    details = {"script": bool(kind_bits % 2),
               "type": "base" if kind_bits < 4 else "pointer" if kind_bits < 6 else "enterprise"}
    if kind_bits < 4:
        stake_header = (0xF0 if kind_bits in (2, 3) else 0xE0) | network
        details["stake_address"] = bech32_encode("stake_test" if testnet else "stake",
                                                 bytes([stake_header]) + payload[29:57])
    if testnet or network != 1:
        return Identifier(value, "payment_address", False, "it's a testnet address, not a mainnet one", details)
    return Identifier(value, "payment_address", True, "", details)


def _bech32(value: str) -> Identifier:
    if value.isupper():
        value = value.lower()
    hrp = value.rpartition("1")[0]
    base = {"addr_test": "payment_address", "addr": "payment_address", "stake_test": "stake_address",
            "stake": "stake_address", "pool": "pool_id", "drep": "drep_id", "drep_script": "drep_id",
            "asset": "asset_fingerprint"}.get(hrp, "unknown")
    if value != value.lower():
        return Identifier(value, base, False, "it mixes upper- and lower-case letters, which a valid "
                                              "one never does; ask for it to be copied again exactly")
    _, payload = bech32_decode(value)
    if payload is None:
        return Identifier(value, base, False, _BAD_CHECKSUM)
    testnet = hrp.endswith("_test")
    if base == "payment_address":
        return _address(value, payload, testnet)
    if base == "stake_address":
        ok = len(payload) == 29 and payload[0] >> 4 in (0xE, 0xF)
        if not ok:
            return Identifier(value, base, False, "it isn't a well-formed stake address")
        if testnet or payload[0] & 0x0F != 1:
            return Identifier(value, base, False, "it's a testnet stake address, not a mainnet one")
        return Identifier(value, base, True, "", {"script": payload[0] >> 4 == 0xF})
    sizes = {"pool_id": (28,), "drep_id": (28, 29), "asset_fingerprint": (20,)}
    if len(payload) not in sizes[base]:
        return Identifier(value, base, False, f"it isn't a well-formed {LABELS[base][2:] if LABELS[base].startswith('a ') else LABELS[base]}")
    return Identifier(value, base)


def _byron(value: str) -> Identifier:
    if any(ch not in _BASE58 for ch in value):
        return Identifier(value, "byron_address", False, "it contains characters a Byron address can't have")
    return Identifier(value, "byron_address", True, "", {"checksum": "not checked"})


def _hex(value: str) -> Identifier:
    raw, _, index = value.partition("#")
    raw = raw.lower()
    n = len(raw)
    if index:
        if n == 64:
            return Identifier(f"{raw}#{index}", "utxo_ref", True, "", {"tx_hash": raw, "index": int(index)})
        return Identifier(value.lower(), "unknown", False,
                          f"the hash before # has {n} characters; a transaction hash has 64")
    if n == 64:
        return Identifier(raw, "hash")
    if n == 56:
        return Identifier(raw, "policy_id")
    if n in (63, 65):
        return Identifier(raw, "hash", False, f"it has {n} characters, but transaction and block hashes have 64: "
                                              f"one character is {'missing' if n == 63 else 'extra'}")
    if 56 < n <= 120 and n % 2 == 0:
        return Identifier(raw, "asset_unit", True, "", {"policy_id": raw[:56], "asset_name_hex": raw[56:]})
    return Identifier(raw, "unknown", False, f"it's {n} hex characters, which isn't the length of any Cardano "
                                             "hash or ID")


def classify(value: str) -> Identifier:
    """What one pasted value is, from its form alone (64-hex hashes stay kind "hash")."""
    if re.match(r"^(?:Ae2|DdzFF)", value):
        return _byron(value)
    if re.match(r"^[0-9A-Fa-f]{40,}(?:#\d{1,4})?$", value):
        return _hex(value)
    return _bech32(value)


def find_identifiers(text: str, limit: int = 10) -> list:
    """The identifiers in a message, first seen first, without repeats."""
    out, seen = [], set()
    for m in TOKEN.finditer(text or ""):
        ident = classify(m.group(1))
        if ident.value not in seen:
            seen.add(ident.value)
            out.append(ident)
        if len(out) >= limit:
            break
    return out


def _short(value: str) -> str:
    return value if len(value) <= 24 else f"{value[:12]}…{value[-6:]}"


def describe(ident: Identifier) -> str:
    """One line for the model: what the value is, checked by the system."""
    line = f"- `{ident.value}` is {ident.label}"
    if not ident.valid:
        return line + f", but it isn't usable: {ident.problem}. Don't look it up or guess a corrected value."
    d = ident.details
    if ident.kind == "payment_address":
        if d.get("stake_address"):
            line += f" ({d['type']} address; its wallet's stake address is {d['stake_address']})"
        else:
            line += f" ({d['type']} address with no stake key, so its wallet's other addresses can't be found)"
        if d.get("script"):
            line += "; it belongs to a script (smart contract), not a person's wallet key"
    elif ident.kind == "stake_address":
        line += ". Its payment addresses are listed by GET /api/accounts/{stake_address}/addresses"
    elif ident.kind == "utxo_ref":
        line += f": output {d['index']} of transaction {d['tx_hash']}"
    elif ident.kind == "hash" and d.get("lookup"):
        line += f" ({d['lookup']})"
    elif ident.kind in ("tx_hash", "block_hash") and d.get("found_by"):
        line += f" (GridScan found it with {d['found_by']})"
    elif ident.kind == "byron_address":
        line += " (its checksum isn't checked here)"
    return line + "."


NOTE_HEAD = "## Identifiers in this message (checked by the system; don't second-guess these)"
NOTE_TAIL = (
    "If the user called any of these something else (for example sent a transaction hash as \"my address\", "
    "or called a stake address a transaction), say in one short sentence what it actually is, then carry on "
    "with the lookup that fits what it really is. If what they want needs a different identifier (a "
    "Midnight redemption check needs a payment address, addr1…; a stake address covers the whole wallet), "
    "say exactly what to send instead.")


def note(idents: list) -> str:
    if not idents:
        return ""
    return "\n\n" + "\n".join([NOTE_HEAD, *(describe(i) for i in idents), "", NOTE_TAIL])
