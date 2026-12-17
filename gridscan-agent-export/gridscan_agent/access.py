"""Who is calling the HTTP server, for which workspace, and which knowledge they may see.

The server holds service-level credentials for the upstream APIs. Each consuming application gets its
own agent key, listed in a callers file (AGENT_CALLERS_FILE, JSON) by its SHA-256, with the knowledge
classes and workspaces it is allowed:

    [{"caller_id": "bridgebot", "key_sha256": "<hex>",
      "data_classes": ["public_web", "org_faq"], "workspaces": ["<instance id>"]},
     {"caller_id": "zendesk-ticket-agent", "key_sha256": "<hex>",
      "data_classes": ["public_web", "org_faq", "internal_tech_note", "uploaded_document",
                       "customer_ticket_solution"], "workspaces": ["<instance id>"]}]

Every Cardano Knowledge Base request made for a caller is then limited, before it is sent, to:
  - the Knowledge Base key for the caller's tier: CARDANO_KB_API_KEY_PUBLIC (kb.read) when the caller
    may only see public classes, otherwise CARDANO_KB_API_KEY_FULL, so the Knowledge Base itself refuses
    what the tier may not see;
  - the workspace the caller named (X-Workspace-Id), which must be one of its workspaces;
  - the caller's knowledge classes (the data_class filter, which can only narrow);
and anything in the response outside those classes or that workspace is dropped before the model, the
caller or the session memory sees it. Nothing in a request (message text, tool arguments) can widen this.

Without a callers file the server behaves as before (one AGENT_API_KEY, one Knowledge Base key).
"""
from __future__ import annotations

import contextvars
import hashlib
import hmac
import json
import os
import re
from dataclasses import dataclass
from typing import Any, Optional

PUBLIC_CLASSES = frozenset({"public_web", "org_faq"})
ALL_CLASSES = frozenset({"public_web", "org_faq", "internal_tech_note", "uploaded_document",
                         "customer_ticket_solution"})
KNOWN_APIS = frozenset({"gridscan", "cardano_kb", "midnight"})
_CALLER_ID = re.compile(r"^[a-z0-9][a-z0-9-]{1,40}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Caller:
    caller_id: str
    key_sha256: str
    data_classes: frozenset
    workspaces: frozenset            # "*" = any workspace the Knowledge Base keys cover
    apis: frozenset = KNOWN_APIS

    def allows_workspace(self, workspace: str) -> bool:
        return bool(workspace) and ("*" in self.workspaces or workspace in self.workspaces)

    @property
    def tier(self) -> str:
        return "public" if self.data_classes <= PUBLIC_CLASSES else "full"

    def describe(self) -> dict:
        """What the caller may do, without any secret."""
        return {"caller_id": self.caller_id, "knowledge_tier": self.tier,
                "knowledge_classes": sorted(self.data_classes),
                "workspaces": sorted(self.workspaces), "apis": sorted(self.apis)}


@dataclass(frozen=True)
class Access:
    """The limits for one request (set per request in `current`)."""
    caller_id: str
    workspace: str                   # "" = none named: no Knowledge Base access
    data_classes: frozenset
    kb_key: str
    apis: frozenset = KNOWN_APIS
    key_classes: frozenset = ALL_CLASSES   # what the tier's Knowledge Base key itself grants


current: contextvars.ContextVar[Optional[Access]] = contextvars.ContextVar("access", default=None)

_callers: dict[str, Caller] = {}


def enforced() -> bool:
    """True when a callers file is loaded: every Knowledge Base request must then carry an Access."""
    return bool(_callers)


def callers() -> dict[str, Caller]:
    return dict(_callers)


def load_callers(path: str = "") -> dict[str, Caller]:
    """Load and check the callers file (AGENT_CALLERS_FILE). Any problem stops the server starting."""
    global _callers
    path = path or os.environ.get("AGENT_CALLERS_FILE", "")
    if not path:
        _callers = {}
        return {}
    with open(path) as f:
        records = json.load(f)
    if not isinstance(records, list) or not records:
        raise ValueError("callers file: expected a non-empty JSON list")
    loaded: dict[str, Caller] = {}
    for r in records:
        cid = str(r.get("caller_id", ""))
        if not _CALLER_ID.match(cid) or cid in loaded:
            raise ValueError(f"callers file: bad or duplicate caller_id {cid!r}")
        sha = str(r.get("key_sha256", "")).lower()
        if not _HEX64.match(sha):
            raise ValueError(f"callers file: {cid}: key_sha256 must be 64 hex characters")
        classes = frozenset(r.get("data_classes") or [])
        if not classes or not classes <= ALL_CLASSES:
            raise ValueError(f"callers file: {cid}: data_classes must be a non-empty subset of {sorted(ALL_CLASSES)}")
        workspaces = frozenset(str(w) for w in (r.get("workspaces") or []) if str(w).strip())
        if not workspaces:
            raise ValueError(f"callers file: {cid}: workspaces must be a non-empty list")
        apis = frozenset(r.get("apis") or KNOWN_APIS)
        if not apis <= KNOWN_APIS:
            raise ValueError(f"callers file: {cid}: apis must be a subset of {sorted(KNOWN_APIS)}")
        if r.get("disabled"):
            continue
        loaded[cid] = Caller(cid, sha, classes, workspaces, apis)
    if not loaded:
        raise ValueError("callers file: every caller is disabled")
    _callers = loaded
    return dict(loaded)


def identify(raw_key: str) -> Optional[Caller]:
    """The caller whose key this is, or None. Compares every record, in constant time each."""
    if not raw_key:
        return None
    digest = hashlib.sha256(raw_key.encode()).hexdigest()
    found = None
    for c in _callers.values():
        if hmac.compare_digest(digest, c.key_sha256):
            found = c
    return found


def kb_key_for(caller: Caller) -> str:
    """The Knowledge Base key for the caller's tier; "" when that key is not configured (fail closed)."""
    name = "CARDANO_KB_API_KEY_PUBLIC" if caller.tier == "public" else "CARDANO_KB_API_KEY_FULL"
    return os.environ.get(name, "")


def access_for(caller: Caller, workspace: str, apis: Optional[list] = None) -> Access:
    """The per-request limits. `apis` (from the request) can only narrow the caller's APIs."""
    allowed = caller.apis if not apis else caller.apis & frozenset(apis)
    ws = workspace if caller.allows_workspace(workspace) else ""
    if not ws:
        allowed = allowed - {"cardano_kb"}
    key_classes = PUBLIC_CLASSES if caller.tier == "public" else ALL_CLASSES
    return Access(caller.caller_id, ws, caller.data_classes, kb_key_for(caller), allowed, key_classes)


def session_key(caller_id: str, workspace: str, session_id: str) -> str:
    """The server-side session name: callers and workspaces never share a session."""
    return f"{caller_id}|{workspace or '-'}|{session_id}"


def session_prefix(caller_id: str) -> str:
    return f"{caller_id}|"


def external_session_id(internal: str) -> str:
    return internal.split("|", 2)[-1]


# --- Knowledge Base requests -------------------------------------------------------------------

_NO_INSTANCE_PARAM = {"/v1/capabilities", "/v1/search-methods", "/v1/schema"}


def _as_filters(value: Any) -> dict:
    """The model sometimes sends filters as a JSON string; anything unusable becomes no filter."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return dict(value) if isinstance(value, dict) else {}


def _narrow(requested: Any, allowed: frozenset) -> list:
    if isinstance(requested, str):
        requested = [requested]
    if not requested:
        return sorted(allowed)
    return sorted(allowed & frozenset(str(x) for x in requested))


def limit_kb_request(acc: Access, path_template: str, method: str, query: dict, body: dict) -> Optional[str]:
    """Apply the caller's limits to one Knowledge Base request, in place. Returns a reason to refuse
    it instead (no workspace, or nothing left to search), else None."""
    if not acc.workspace or "cardano_kb" not in acc.apis:
        return "The Knowledge Base is not available for this request (no authorised workspace)."
    if not acc.kb_key:
        return "The Knowledge Base is not configured for this caller."
    if path_template not in _NO_INSTANCE_PARAM:
        query["instance_id"] = acc.workspace           # replaces anything the model sent
    # Without a class filter in the request, a filter is added only when the tier key grants more than
    # the caller may see; otherwise the key's own scopes are the limit (an added all-classes filter only
    # slows the Knowledge Base's query down, past its statement timeout for some searches).
    must_narrow = not (acc.key_classes <= acc.data_classes)
    if "data_class" in query or (must_narrow and path_template in ("/v1/entries", "/v1/chunks", "/v1/stats", "/v1/coverage")):
        classes = _narrow(query.get("data_class"), acc.data_classes)
        if not classes:
            return "None of the requested knowledge classes are available to this caller."
        query["data_class"] = classes
    if method == "POST" and path_template.startswith("/v1/search"):
        searches = body.get("searches") if path_template == "/v1/search/batch" else None
        targets = [s for s in searches if isinstance(s, dict)] if isinstance(searches, list) else [body]
        for target in targets:
            filters = _as_filters(target.get("filters"))
            if not must_narrow and not filters.get("data_classes"):
                target["filters"] = filters
                continue
            classes = _narrow(filters.get("data_classes"), acc.data_classes)
            if not classes:
                return "None of the requested knowledge classes are available to this caller."
            filters["data_classes"] = classes
            target["filters"] = filters
    return None


def _visible(node: dict, acc: Access) -> bool:
    dc = node.get("data_class")
    if dc is not None and dc not in acc.data_classes:
        return False
    inst = node.get("instance_id")
    if inst is not None and inst != acc.workspace:
        return False
    return True


def filter_kb_payload(payload: Any, acc: Access) -> Any:
    """Drop every record outside the caller's classes or workspace (defence in depth: the Knowledge
    Base key and filters already exclude them)."""
    def walk(node: Any) -> Any:
        if isinstance(node, list):
            return [walk(x) for x in node if not (isinstance(x, dict) and not _visible(x, acc))]
        if isinstance(node, dict):
            return {k: (None if isinstance(v, dict) and not _visible(v, acc) else walk(v)) for k, v in node.items()}
        return node
    if isinstance(payload, dict) and not _visible(payload, acc):
        return {"error": True, "status_code": 404, "message": "Not found."}
    return walk(payload)
