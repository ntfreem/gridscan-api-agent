"""
FastAPI test server for the Gridscan Agent.

Provides a REST API and a simple web UI to test the agent
without needing to integrate it into your main application.

Usage:
    uvicorn gridscan_agent.test_server:app --port 8099
    # or
    python -m gridscan_agent.test_server

Security settings (environment variables):
    AGENT_API_KEY       If set, every /api/* request except /api/health must send it in the
                        X-API-Key header. The web pages ask for it once and keep it in the browser.
    AGENT_CORS_ORIGINS  Comma-separated origins (https://app.example.com) whose pages may call this
                        API from a browser. Default: none; the pages served here always work.
    AGENT_HOST          Interface for `python -m gridscan_agent.test_server`. Default 127.0.0.1
                        (this machine only); 0.0.0.0 listens on every interface.
    AGENT_CALLERS_FILE  Per-application keys and limits (see access.py). When set, AGENT_API_KEY is not
                        used: each application sends its own key in X-API-Key and the workspace it acts
                        for in X-Workspace-Id; sessions, logs and knowledge are limited to that caller.
    CARDANO_KB_API_KEY_PUBLIC / CARDANO_KB_API_KEY_FULL
                        Knowledge Base keys for public-tier and full-tier callers (AGENT_CALLERS_FILE).
"""
import hmac
import os
import json
import time
import uuid
import asyncio
import logging

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from gridscan_agent import GridscanAgent, AgentConfig, access
from gridscan_agent.agent import collect_evidence, evidence_record

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("gridscan_agent.test_server")

app = FastAPI(
    title="Gridscan Agent Test Server",
    description="Test interface for the Cardano Gridscan AI Agent",
    version="1.0.0",
)

# Paths anyone may call without the API key: liveness checks only.
OPEN_API_PATHS = {"/api/health"}


STARTED_AT = time.time()


@app.middleware("http")
async def require_api_key(request: Request, call_next):
    """With AGENT_API_KEY set, every /api/* request except OPEN_API_PATHS needs a matching
    X-API-Key header. With a callers file (access.py), the key identifies the calling application,
    and X-Workspace-Id, when sent, must be one of its workspaces."""
    path = request.url.path
    if access.enforced():
        request.state.caller = None
        request.state.workspace = ""
        if path.startswith("/api/") and path not in OPEN_API_PATHS and request.method != "OPTIONS":
            caller = access.identify(request.headers.get("x-api-key", ""))
            if caller is None:
                return JSONResponse({"detail": "Missing or wrong X-API-Key header"}, status_code=401)
            workspace = request.headers.get("x-workspace-id", "").strip()
            if workspace and not caller.allows_workspace(workspace):
                return JSONResponse({"detail": "This key is not authorised for that workspace"}, status_code=403)
            request.state.caller = caller
            request.state.workspace = workspace
        return await call_next(request)
    expected = os.environ.get("AGENT_API_KEY", "")
    if (expected and path.startswith("/api/") and path not in OPEN_API_PATHS
            and request.method != "OPTIONS"):
        given = request.headers.get("x-api-key", "")
        if not hmac.compare_digest(given.encode(), expected.encode()):
            return JSONResponse({"detail": "Missing or wrong X-API-Key header"}, status_code=401)
    return await call_next(request)


# Browsers may call this API only from pages served here, unless AGENT_CORS_ORIGINS lists others.
# (Added after the key check, so it runs first and answers CORS preflight requests itself.)
CORS_ORIGINS = [o.strip() for o in os.environ.get("AGENT_CORS_ORIGINS", "").split(",") if o.strip()]
if CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=CORS_ORIGINS,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Content-Type", "X-API-Key"],
    )

# Global agent instance — initialized on startup
_agent: GridscanAgent | None = None


@app.on_event("startup")
async def startup():
    global _agent
    config = AgentConfig(
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        gridscan_api_key=os.environ.get("GRIDSCAN_API_KEY", ""),
        model=os.environ.get("AGENT_MODEL", "claude-sonnet-5-5"),
        gridscan_base_url=os.environ.get("GRIDSCAN_BASE_URL", "https://ada.api.gridscan.io"),
        routing_mode=os.environ.get("AGENT_API_ROUTING_MODE", "auto"),
    )
    _agent = GridscanAgent(config=config)
    loaded = access.load_callers()
    if loaded:
        logger.info(f"Callers file loaded: {', '.join(sorted(loaded))} (AGENT_API_KEY is not used)")
        for c in loaded.values():
            if not access.kb_key_for(c):
                logger.warning(f"No Knowledge Base key for caller {c.caller_id} ({c.tier} tier): "
                               f"its Knowledge Base requests will be refused")
    elif not os.environ.get("AGENT_API_KEY"):
        logger.warning("AGENT_API_KEY is not set: anyone who can reach this server can chat (on your "
                       "Anthropic bill) and read every session. Set it before exposing the server.")
    # Lazy init — tools loaded on first chat call
    logger.info("Agent created (tools load on first request)")


@app.on_event("shutdown")
async def shutdown():
    if _agent:
        await _agent.close()


# --- API Models ---

class ChatRequest(BaseModel):
    message: str
    session_id: str = ""
    # Optional narrowing to some of the caller's APIs ("gridscan", "cardano_kb"); never widens.
    apis: list[str] | None = None
    # The caller's Anthropic key for this request (BridgeBot's API Integrations key); else
    # ANTHROPIC_API_KEY. Used for this request only, never stored or logged.
    api_key: str | None = Field(default=None, repr=False)

class ChatResponse(BaseModel):
    reply: str
    tool_calls: list
    session_id: str
    tokens_used: dict
    raw_json: list | None = None
    model: str | None = None
    key_source: str | None = None    # "request" (the caller's key) or "operator" (ANTHROPIC_API_KEY)
    apis_used: list | None = None    # V2: which APIs were consulted
    evidence: list | None = None     # Knowledge Base records retrieved for this answer (caller-visible only)
    workspace: str | None = None


def _caller(request: Request):
    return getattr(request.state, "caller", None)


def _workspace(request: Request) -> str:
    return getattr(request.state, "workspace", "") or ""


def _session(request: Request, session_id: str) -> str:
    """The server-side session for this caller and workspace (sessions are never shared)."""
    caller = _caller(request)
    return access.session_key(caller.caller_id, _workspace(request), session_id) if caller else session_id


# --- Endpoints ---

@app.post("/api/chat", response_model=ChatResponse)
async def chat(req: ChatRequest, request: Request):
    """Send a message to the agent and get a response."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    if not req.message.strip():
        raise HTTPException(400, "Message cannot be empty")

    session_id = req.session_id or str(uuid.uuid4())
    caller = _caller(request)

    from gridscan_agent.agent import request_api_key
    token = request_api_key.set((req.api_key or "").strip())
    acc_token = access.current.set(access.access_for(caller, _workspace(request), req.apis)) if caller else None
    try:
        result = await _agent.chat(_session(request, session_id), req.message)
        result["session_id"] = session_id
        result["workspace"] = _workspace(request) or None
        return ChatResponse(**result)
    except Exception as e:
        logger.error(f"Chat error: {e}", exc_info=True)
        raise HTTPException(500, str(e))
    finally:
        if acc_token is not None:
            access.current.reset(acc_token)
        request_api_key.reset(token)


@app.get("/api/tools")
async def list_tools():
    """List all available API tools."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    return {
        "count": _agent.tool_count,
        "tools": _agent.tool_names,
    }


@app.get("/api/sessions")
async def list_sessions(request: Request):
    """List active sessions (with a callers file: only this caller's, in the workspace it names)."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    sessions = _agent.list_sessions()
    caller = _caller(request)
    if caller:
        prefix = access.session_key(caller.caller_id, _workspace(request), "")
        sessions = [access.external_session_id(s) for s in sessions if s.startswith(prefix)]
    return {"sessions": sessions}


@app.get("/api/sessions/{session_id}/memory")
async def session_memory(session_id: str, request: Request):
    """Get the memory state for a session (only the caller's own)."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    return _agent.get_session_memory(_session(request, session_id))


@app.delete("/api/sessions/{session_id}")
async def clear_session(session_id: str, request: Request):
    """Clear a session's history (only the caller's own)."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    _agent.clear_session(_session(request, session_id))
    return {"cleared": True}


@app.get("/api/log")
async def api_call_log(request: Request):
    """Get the API call audit log (with a callers file: only this caller's calls)."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    calls = _agent.api_call_log
    caller = _caller(request)
    if caller:
        calls = [c for c in calls if c.get("caller") == caller.caller_id]
    return {"calls": calls[-100:]}


@app.get("/api/caller")
async def whoami(request: Request):
    """Which application this key belongs to and what it may use; never any secret."""
    caller = _caller(request)
    if not caller:
        return {"caller_id": None, "mode": "single-key" if os.environ.get("AGENT_API_KEY") else "open"}
    out = caller.describe()
    out["workspace"] = _workspace(request) or None
    out["knowledge_base_key_configured"] = bool(access.kb_key_for(caller))
    out["mode"] = "per-caller"
    return out


def _tool(name: str):
    resolved = _agent.registry.resolve_tool(name) if _agent and _agent.v2_mode else None
    return resolved if resolved else (None, None)


@app.get("/api/status")
async def status(request: Request, deep: bool = False):
    """Service status for dashboards: version, tool counts and upstream API state. With deep=true it
    also checks each upstream API's reachability and this server's credentials for it: one cheap
    Gridscan call and one Knowledge Base capabilities call, returning no knowledge or chain data."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    if not _agent._initialized:
        await _agent.initialize()
    out = {"service": "Gridscan API Agent", "version": app_version(), "revision": os.environ.get("AGENT_REVISION") or None,
           "uptime_seconds": int(time.time() - STARTED_AT), "initialized": _agent._initialized, "apis": {}}
    total = 0
    for api_id in (_agent.registry.api_ids if _agent.v2_mode else []):
        entry = _agent.registry.get_api(api_id)
        if not entry:
            continue
        info = {"name": entry.registration.name, "tools": len(entry.tools), "healthy": entry.healthy}
        if entry.client and hasattr(entry.client, "circuit_breaker"):
            info["circuit_breaker"] = entry.client.circuit_breaker.get_status().get("state")
        total += len(entry.tools)
        out["apis"][api_id] = info
    out["tools_total"] = total
    if deep:
        caller = _caller(request)
        acc = access.access_for(caller, _workspace(request)) if caller else None
        token = access.current.set(acc) if acc else None
        try:
            for api_id, info in out["apis"].items():
                t0 = time.monotonic()
                check = await _agent.registry.health_check(api_id)
                info["reachable"] = check.get("status") == "ok"
                info["reachability_ms"] = int((time.monotonic() - t0) * 1000)
                if api_id == "cardano_kb":
                    client, tool_def = _tool("cardano_kb_getCapabilities")
                    r = await client.call_tool(tool_def, {}) if client else {"success": False, "status_code": 0, "data": "not loaded"}
                    data = r.get("data") if isinstance(r.get("data"), dict) else {}
                    info["auth"] = {"ok": bool(r.get("success")), "status_code": r.get("status_code"),
                                    "duration_ms": r.get("duration_ms"),
                                    "knowledge_classes": data.get("your_data_classes"),
                                    "detail": None if r.get("success") else str(r.get("data"))[:200]}
                elif api_id == "gridscan":
                    # The latest block: small, needs the key, no chain data is returned to the caller.
                    name = next((t["name"] for t in entry_tools(api_id) if t.get("_path") == "/api/blocks/latest"), None)
                    client, tool_def = _tool(name) if name else (None, None)
                    r = await client.call_tool(tool_def, {}) if client else {"success": False, "status_code": 0, "data": "no latest-block tool"}
                    info["auth"] = {"ok": bool(r.get("success")), "status_code": r.get("status_code"),
                                    "duration_ms": r.get("duration_ms"),
                                    "detail": None if r.get("success") else str(r.get("data"))[:200]}
        finally:
            if token is not None:
                access.current.reset(token)
    return out


def entry_tools(api_id: str) -> list:
    entry = _agent.registry.get_api(api_id)
    return list(entry.tools) if entry else []


def app_version() -> str:
    return "2.0.0"


EVIDENCE_GROUPS = ("knowledge", "ticket_solutions", "urls", "documents")
_available_cache: dict = {}


class EvidenceRequest(BaseModel):
    query: str = Field(min_length=1, max_length=1000)
    groups: list[str] | None = None        # BridgeBot search groups; none = one search over everything
    entry_ids: list[str] | None = None     # only these entries (e.g. the ones linked to a ticket)
    limit: int = Field(default=12, ge=1, le=50)


class EntriesRequest(BaseModel):
    entry_ids: list[str] = Field(min_length=1, max_length=20)


def _evidence_access(request: Request):
    """The caller's limits for an evidence request; a workspace is required."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    caller = _caller(request)
    if access.enforced() and caller is None:
        raise HTTPException(401, "Missing or wrong X-API-Key header")
    if caller is None:
        raise HTTPException(400, "Evidence requests need per-caller access (AGENT_CALLERS_FILE)")
    workspace = _workspace(request)
    if not workspace:
        raise HTTPException(400, "Send the workspace in the X-Workspace-Id header")
    acc = access.access_for(caller, workspace)
    if "cardano_kb" not in acc.apis:
        raise HTTPException(403, "This key may not use the Knowledge Base")
    return acc


async def _knowledge_available(acc) -> bool | None:
    """Whether the workspace has any active knowledge this caller may see (cached for a minute)."""
    key = (acc.caller_id, acc.workspace)
    hit = _available_cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    client, tool_def = _tool("cardano_kb_listEntries")
    if not client:
        return None
    r = await client.call_tool(tool_def, {"limit": 1, "is_active": True, "fields": "identifiers"})
    if not r.get("success") or not isinstance(r.get("data"), dict):
        return None
    value = bool(r["data"].get("data"))
    _available_cache[key] = (time.time(), value)
    return value


class ToolCallRequest(BaseModel):
    arguments: dict = Field(default_factory=dict)


# APIs whose tools can be called directly (fixed lookups, no model). The Knowledge Base is not one of
# them: its results go through /api/evidence, which applies the caller's knowledge limits.
DIRECT_CALL_APIS = frozenset({"gridscan", "midnight"})


@app.post("/api/tools/{tool_name}/call")
async def call_tool(tool_name: str, req: ToolCallRequest, request: Request):
    """One read-only API call by tool name, without the model: for fixed lookups such as an address's
    redemption schedule. The same rate limits, circuit breaker and call log apply as for chat."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    caller = _caller(request)
    if access.enforced() and caller is None:
        raise HTTPException(401, "Missing or wrong X-API-Key header")
    if not _agent._initialized:
        await _agent.initialize()
    client, tool_def = _tool(tool_name)
    if not client:
        raise HTTPException(404, f"Unknown tool: {tool_name}")
    api_id = tool_def.get("_api_id") or ""
    if api_id not in DIRECT_CALL_APIS or tool_def.get("_method") != "GET":
        raise HTTPException(403, "Only read-only Gridscan and Midnight tools can be called directly")
    acc = access.access_for(caller, _workspace(request)) if caller else None
    if acc is not None and api_id not in acc.apis:
        raise HTTPException(403, f"This key may not use the {api_id} API")
    unknown = sorted(set(req.arguments) - set(tool_def.get("_params_map") or {}))
    if unknown:
        raise HTTPException(422, f"Unknown argument(s) for {tool_name}: {', '.join(unknown)}")
    token = access.current.set(acc) if acc is not None else None
    try:
        r = await client.call_tool(tool_def, req.arguments)
    finally:
        if token is not None:
            access.current.reset(token)
    return {"tool": tool_name, "api_id": api_id, "success": bool(r.get("success")),
            "status_code": r.get("status_code"), "endpoint": r.get("endpoint"),
            "duration_ms": r.get("duration_ms"), "data": r.get("data")}


class IdentifyRequest(BaseModel):
    text: str = Field(..., max_length=4000)
    lookup: bool = True


@app.post("/api/identify")
async def identify(req: IdentifyRequest, request: Request):
    """What each Cardano identifier in a text really is: payment or stake address, pool or DRep ID,
    asset, transaction or block hash, and whether it's mistyped or cut off. Prefixes and checksums
    are checked here; a 64-hex hash is looked up on GridScan (transaction, then block) when lookup is
    on and the caller may use GridScan. No model is involved."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    caller = _caller(request)
    if access.enforced() and caller is None:
        raise HTTPException(401, "Missing or wrong X-API-Key header")
    if not _agent._initialized:
        await _agent.initialize()
    acc = access.access_for(caller, _workspace(request)) if caller else None
    token = access.current.set(acc) if acc is not None else None
    try:
        found = await _agent.identify(req.text, probe=req.lookup)
    finally:
        if token is not None:
            access.current.reset(token)
    return {"identifiers": [i.to_dict() for i in found]}


@app.post("/api/evidence")
async def evidence(req: EvidenceRequest, request: Request):
    """Knowledge Base evidence for a question, chosen by this server (hybrid BM25 + semantic ranking,
    falling back to BM25 when the embedder is down), limited to the caller's workspace and knowledge
    classes. One search per requested group, so each kind of source gets its own share."""
    acc = _evidence_access(request)
    groups = req.groups or [None]
    bad = [g for g in groups if g is not None and g not in EVIDENCE_GROUPS]
    if bad:
        raise HTTPException(422, f"Unknown group(s): {', '.join(bad)}; use {', '.join(EVIDENCE_GROUPS)}")
    if not _agent._initialized:
        await _agent.initialize()
    client, tool_def = _tool("cardano_kb_searchHybrid")
    if not client:
        raise HTTPException(503, "The Knowledge Base is not loaded")
    started = time.monotonic()
    token = access.current.set(acc)
    try:
        async def one(group):
            filters = {}
            if group:
                filters["group"] = group
            if req.entry_ids:
                filters["entry_ids"] = req.entry_ids[:100]
            return await client.call_tool(tool_def, {"query": req.query, "limit": req.limit, "filters": filters})

        results = await asyncio.gather(*(one(g) for g in groups))
        available = await _knowledge_available(acc)
    finally:
        access.current.reset(token)
    out_groups, errors = {}, {}
    for g, r in zip(groups, results):
        name = g or "all"
        if r.get("success") and isinstance(r.get("data"), dict):
            hits = []
            collect_evidence(hits, r["data"].get("data") or [])
            out_groups[name] = hits
        else:
            out_groups[name] = []
            errors[name] = {"status_code": r.get("status_code"), "message": str(r.get("data"))[:300]}
    return {"workspace": acc.workspace, "caller_id": acc.caller_id, "method": "hybrid",
            "groups": out_groups, "errors": errors, "knowledge_available": available,
            "took_ms": int((time.monotonic() - started) * 1000)}


@app.post("/api/evidence/entries")
async def evidence_entries(req: EntriesRequest, request: Request):
    """Full text of specific entries (e.g. Tech Notes chosen for a ticket), within the caller's limits."""
    acc = _evidence_access(request)
    if not _agent._initialized:
        await _agent.initialize()
    client, tool_def = _tool("cardano_kb_getEntry")
    if not client:
        raise HTTPException(503, "The Knowledge Base is not loaded")
    token = access.current.set(acc)
    try:
        results = await asyncio.gather(*(client.call_tool(tool_def, {"entry_id": e, "fields": "identifiers,metadata,content,provenance"})
                                         for e in dict.fromkeys(req.entry_ids)))
    finally:
        access.current.reset(token)
    entries, missing = [], []
    for e, r in zip(dict.fromkeys(req.entry_ids), results):
        data = r.get("data")
        if isinstance(data, dict) and isinstance(data.get("data"), dict):    # the KB's {"data": {...}, "meta"} envelope
            data = data["data"]
        if r.get("success") and isinstance(data, dict) and data.get("entry_id"):
            entries.append(evidence_record({**data, "content": data.get("content") or ""}) | {"content": data.get("content") or ""})
        else:
            missing.append(e)
    return {"workspace": acc.workspace, "entries": entries, "missing": missing}


@app.get("/api/health")
async def health():
    result = {
        "status": "ok",
        "tools_loaded": _agent.tool_count if _agent else 0,
        "initialized": _agent is not None and _agent._initialized,
        "version": "2.0.0",
    }
    if _agent and _agent.v2_mode:
        result["v2_mode"] = True
        result["apis"] = {}
        for api_id in _agent.registry.api_ids:
            entry = _agent.registry.get_api(api_id)
            if entry:
                api_info = {
                    "name": entry.registration.name,
                    "tools": len(entry.tools),
                    "has_base_url": bool(entry.registration.base_url),
                    "healthy": entry.healthy,
                }
                # Include circuit breaker status if the client has one
                if entry.client and hasattr(entry.client, 'circuit_breaker'):
                    api_info["circuit_breaker"] = entry.client.circuit_breaker.get_status()
                result["apis"][api_id] = api_info
    return result


@app.get("/api/analytics")
async def analytics():
    """Get endpoint usage analytics."""
    if not _agent:
        raise HTTPException(500, "Agent not initialized")
    return _agent.api_analytics


# --- Web Pages ---

@app.get("/", response_class=HTMLResponse)
async def test_ui():
    return TEST_UI_HTML


@app.get("/analytics", response_class=HTMLResponse)
async def analytics_dashboard():
    return ANALYTICS_HTML


TEST_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Gridscan Agent Tester</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'SF Mono', 'Fira Code', 'JetBrains Mono', monospace;
    background: #0B0F19; color: #E2E8F0; min-height: 100vh;
  }
  .container { max-width: 900px; margin: 0 auto; padding: 20px; }
  .header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 16px; }
  h1 { font-size: 20px; font-weight: 700; color: #60A5FA; margin-bottom: 4px; }
  .subtitle { font-size: 12px; color: #64748B; }
  .nav-link { font-size: 11px; color: #3B82F6; text-decoration: none; padding: 6px 12px; border: 1px solid #1E3A5F; border-radius: 6px; transition: all 0.2s; }
  .nav-link:hover { background: #1E3A5F; color: #60A5FA; }
  .chat-box {
    background: #111827; border: 1px solid #1E293B; border-radius: 12px;
    height: 500px; overflow-y: auto; padding: 16px; margin-bottom: 12px;
  }
  .msg { margin-bottom: 12px; padding: 10px 14px; border-radius: 8px; font-size: 13px; line-height: 1.6; }
  .msg.user { background: #1E3A5F; border-left: 3px solid #3B82F6; }
  .msg.agent { background: #1A2332; border-left: 3px solid #34D399; }
  .msg.raw { background: #0F1A12; border-left: 3px solid #22C55E; }
  .msg.system { background: #1E1E2E; border-left: 3px solid #64748B; font-size: 11px; color: #94A3B8; }
  .msg pre { background: #0B0F19; padding: 8px 10px; border-radius: 6px; overflow-x: auto; margin: 6px 0; font-size: 11px; max-height: 400px; }
  .msg code { font-family: inherit; }
  .tool-call { font-size: 10px; color: #FBBF24; padding: 2px 0; }
  .tool-call.success { color: #34D399; }
  .tool-call.error { color: #F43F5E; }
  .input-row { display: flex; gap: 8px; }
  .input-row input {
    flex: 1; padding: 12px 16px; background: #111827; border: 1px solid #1E293B;
    border-radius: 8px; color: #E2E8F0; font-family: inherit; font-size: 13px;
    outline: none; transition: border-color 0.2s;
  }
  .input-row input:focus { border-color: #3B82F6; }
  .input-row button {
    padding: 12px 24px; background: #3B82F6; border: none; border-radius: 8px;
    color: white; font-family: inherit; font-size: 13px; font-weight: 600;
    cursor: pointer; transition: background 0.2s;
  }
  .input-row button:hover { background: #2563EB; }
  .input-row button:disabled { background: #1E293B; color: #64748B; cursor: not-allowed; }
  .meta { display: flex; gap: 16px; margin-top: 10px; font-size: 10px; color: #64748B; }
  .meta span { display: flex; align-items: center; gap: 4px; }
  .commands { margin-top: 8px; font-size: 10px; color: #475569; }
  .commands code { color: #60A5FA; background: #1E293B; padding: 1px 5px; border-radius: 3px; }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <h1>Gridscan Agent Tester</h1>
      <p class="subtitle">Cardano blockchain data via AI tool-calling</p>
    </div>
    <a href="/analytics" class="nav-link">Endpoint Analytics</a>
  </div>
  <div class="chat-box" id="chat"></div>
  <div class="input-row">
    <input id="input" placeholder="Ask about Cardano... e.g. 'Show me the latest block'" autofocus
      onkeydown="if(event.key==='Enter')send()" />
    <button id="btn" onclick="send()">Send</button>
  </div>
  <div class="meta">
    <span id="tools">Loading tools...</span>
    <span id="session">Session: --</span>
    <span id="tokens">Tokens: --</span>
  </div>
  <div class="commands">
    Commands: <code>/raw &lt;query&gt;</code> complete unformatted JSON &nbsp;|&nbsp;
    <code>/tools</code> list all endpoints
  </div>
</div>
<script>
// Adds the X-API-Key header when this server needs one; asks for the key once, on the first 401.
const KEY_NAME = 'gridscanAgentApiKey';
async function apiFetch(path, options) {
  options = options || {};
  for (let attempt = 0; ; attempt++) {
    const headers = Object.assign({}, options.headers || {});
    const key = localStorage.getItem(KEY_NAME);
    if (key) headers['X-API-Key'] = key;
    const res = await fetch(path, Object.assign({}, options, {headers: headers}));
    if (res.status !== 401 || attempt > 0) return res;
    const entered = prompt('This server needs its API key (AGENT_API_KEY):');
    if (!entered) return res;
    localStorage.setItem(KEY_NAME, entered.trim());
  }
}
</script>
<script>
const chatEl = document.getElementById('chat');
const inputEl = document.getElementById('input');
const btnEl = document.getElementById('btn');
let sessionId = 'test-' + Math.random().toString(36).slice(2, 8);
document.getElementById('session').textContent = 'Session: ' + sessionId;

apiFetch('/api/tools').then(r=>r.json()).then(d=>{
  document.getElementById('tools').textContent = d.count + ' tools loaded';
});

function addMsg(role, html) {
  const div = document.createElement('div');
  div.className = 'msg ' + role;
  div.innerHTML = html;
  chatEl.appendChild(div);
  chatEl.scrollTop = chatEl.scrollHeight;
}

function escHtml(s) {
  return s.replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function formatReply(text) {
  text = text.replace(/```json\\n([\\s\\S]*?)```/g, '<pre><code>$1</code></pre>');
  text = text.replace(/```([\\s\\S]*?)```/g, '<pre><code>$1</code></pre>');
  text = text.replace(/`([^`]+)`/g, '<code>$1</code>');
  text = text.replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>');
  text = text.replace(/\\n/g, '<br>');
  return text;
}

async function send() {
  const msg = inputEl.value.trim();
  if (!msg) return;
  inputEl.value = '';
  btnEl.disabled = true;
  const isRaw = msg.toLowerCase().startsWith('/raw');

  addMsg('user', escHtml(msg));
  addMsg('system', 'Thinking...');

  try {
    const res = await apiFetch('/api/chat', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ message: msg, session_id: sessionId }),
    });
    chatEl.removeChild(chatEl.lastChild);

    if (!res.ok) {
      const err = await res.json().catch(()=>({detail:'Unknown error'}));
      addMsg('system', 'Error: ' + escHtml(err.detail || JSON.stringify(err)));
      return;
    }

    const data = await res.json();

    if (data.tool_calls && data.tool_calls.length) {
      let tcHtml = data.tool_calls.map(tc => {
        const cls = tc.success ? 'success' : 'error';
        return '<div class="tool-call ' + cls + '">' + escHtml(tc.endpoint) + ' -> ' + tc.status_code + ' (' + tc.duration_ms + 'ms)</div>';
      }).join('');
      addMsg('system', tcHtml);
    }

    // If raw mode and we have raw_json, show it directly
    if (isRaw && data.raw_json && data.raw_json.length) {
      data.raw_json.forEach(function(rj) {
        const jsonStr = JSON.stringify(rj.data, null, 2);
        addMsg('raw', '<strong>' + escHtml(rj.endpoint || rj.tool) + '</strong><pre><code>' + escHtml(jsonStr) + '</code></pre>');
      });
    } else {
      addMsg('agent', formatReply(escHtml(data.reply)));
    }

    if (data.tokens_used) {
      document.getElementById('tokens').textContent =
        'Tokens: ' + data.tokens_used.input + ' in / ' + data.tokens_used.output + ' out';
    }
  } catch(e) {
    chatEl.removeChild(chatEl.lastChild);
    addMsg('system', 'Error: ' + escHtml(e.message));
  } finally {
    btnEl.disabled = false;
    inputEl.focus();
  }
}
</script>
</body>
</html>
"""


ANALYTICS_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Endpoint Analytics — Gridscan Agent</title>
<style>
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    font-family: 'SF Mono', 'Fira Code', 'JetBrains Mono', monospace;
    background: #0B0F19; color: #E2E8F0; min-height: 100vh;
  }
  .container { max-width: 1100px; margin: 0 auto; padding: 20px; }
  .header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 24px; }
  h1 { font-size: 20px; font-weight: 700; color: #60A5FA; }
  .subtitle { font-size: 12px; color: #64748B; margin-top: 2px; }
  .nav-link { font-size: 11px; color: #3B82F6; text-decoration: none; padding: 6px 12px; border: 1px solid #1E3A5F; border-radius: 6px; transition: all 0.2s; }
  .nav-link:hover { background: #1E3A5F; color: #60A5FA; }
  .stats-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 12px; margin-bottom: 24px; }
  .stat-card {
    background: #111827; border: 1px solid #1E293B; border-radius: 10px; padding: 16px;
    text-align: center;
  }
  .stat-value { font-size: 28px; font-weight: 700; color: #E2E8F0; line-height: 1.2; }
  .stat-value.green { color: #34D399; }
  .stat-value.blue { color: #60A5FA; }
  .stat-value.yellow { color: #FBBF24; }
  .stat-value.red { color: #F43F5E; }
  .stat-label { font-size: 10px; color: #64748B; text-transform: uppercase; letter-spacing: 0.1em; margin-top: 4px; }
  .table-wrap {
    background: #111827; border: 1px solid #1E293B; border-radius: 10px;
    overflow: hidden;
  }
  .table-header { padding: 14px 18px; border-bottom: 1px solid #1E293B; display: flex; align-items: center; justify-content: space-between; }
  .table-header h2 { font-size: 14px; font-weight: 600; color: #E2E8F0; }
  .table-header .refresh { font-size: 10px; color: #3B82F6; cursor: pointer; border: none; background: none; font-family: inherit; }
  .table-header .refresh:hover { color: #60A5FA; }
  table { width: 100%; border-collapse: collapse; }
  th { text-align: left; padding: 10px 18px; font-size: 10px; color: #64748B; text-transform: uppercase; letter-spacing: 0.08em; border-bottom: 1px solid #1E293B; }
  td { padding: 10px 18px; font-size: 12px; border-bottom: 1px solid rgba(30,41,59,0.5); }
  tr:hover { background: rgba(59,130,246,0.04); }
  .bar-wrap { width: 100%; height: 6px; background: #1E293B; border-radius: 3px; overflow: hidden; }
  .bar { height: 100%; border-radius: 3px; transition: width 0.5s; }
  .bar.ok { background: #34D399; }
  .bar.warn { background: #FBBF24; }
  .bar.err { background: #F43F5E; }
  .badge { display: inline-block; font-size: 9px; font-weight: 600; padding: 2px 7px; border-radius: 10px; }
  .badge.ok { color: #34D399; background: rgba(52,211,153,0.1); }
  .badge.warn { color: #FBBF24; background: rgba(251,191,36,0.1); }
  .badge.err { color: #F43F5E; background: rgba(244,63,94,0.1); }
  .empty { text-align: center; padding: 40px; color: #64748B; font-size: 13px; }
  .coverage-ring { width: 80px; height: 80px; margin: 0 auto; }
</style>
</head>
<body>
<div class="container">
  <div class="header">
    <div>
      <h1>Endpoint Analytics</h1>
      <p class="subtitle" id="subtitle">Loading...</p>
    </div>
    <a href="/" class="nav-link">Back to Chat</a>
  </div>

  <div class="stats-row" id="stats"></div>

  <div class="table-wrap">
    <div class="table-header">
      <h2>Endpoint Usage</h2>
      <button class="refresh" onclick="loadAnalytics()">Refresh</button>
    </div>
    <div id="table-body"></div>
  </div>
</div>

<script>
// Adds the X-API-Key header when this server needs one; asks for the key once, on the first 401.
const KEY_NAME = 'gridscanAgentApiKey';
async function apiFetch(path, options) {
  options = options || {};
  for (let attempt = 0; ; attempt++) {
    const headers = Object.assign({}, options.headers || {});
    const key = localStorage.getItem(KEY_NAME);
    if (key) headers['X-API-Key'] = key;
    const res = await fetch(path, Object.assign({}, options, {headers: headers}));
    if (res.status !== 401 || attempt > 0) return res;
    const entered = prompt('This server needs its API key (AGENT_API_KEY):');
    if (!entered) return res;
    localStorage.setItem(KEY_NAME, entered.trim());
  }
}
</script>
<script>
async function loadAnalytics() {
  try {
    const res = await apiFetch('/api/analytics');
    const data = await res.json();
    renderStats(data);
    renderTable(data);
    document.getElementById('subtitle').textContent =
      data.total_calls + ' total calls across ' + data.unique_endpoints_used + ' of ' + data.total_endpoints_available + ' endpoints';
  } catch(e) {
    document.getElementById('subtitle').textContent = 'Error loading analytics';
  }
}

function renderStats(data) {
  const el = document.getElementById('stats');
  el.innerHTML = `
    <div class="stat-card">
      <div class="stat-value blue">${data.total_calls}</div>
      <div class="stat-label">Total API Calls</div>
    </div>
    <div class="stat-card">
      <div class="stat-value green">${data.unique_endpoints_used}</div>
      <div class="stat-label">Endpoints Used</div>
    </div>
    <div class="stat-card">
      <div class="stat-value ${data.coverage_pct > 50 ? 'green' : data.coverage_pct > 20 ? 'yellow' : 'red'}">${data.coverage_pct}%</div>
      <div class="stat-label">Coverage</div>
    </div>
    <div class="stat-card">
      <div class="stat-value yellow">${data.avg_duration_ms}ms</div>
      <div class="stat-label">Avg Latency</div>
    </div>
    <div class="stat-card">
      <div class="stat-value ${data.error_rate > 10 ? 'red' : data.error_rate > 0 ? 'yellow' : 'green'}">${data.error_rate}%</div>
      <div class="stat-label">Error Rate</div>
    </div>
    <div class="stat-card">
      <div class="stat-value">${data.total_errors}</div>
      <div class="stat-label">Total Errors</div>
    </div>
  `;
}

function renderTable(data) {
  const el = document.getElementById('table-body');
  const eps = data.endpoints;
  const keys = Object.keys(eps);

  if (!keys.length) {
    el.innerHTML = '<div class="empty">No API calls recorded yet. Start chatting to generate analytics.</div>';
    return;
  }

  const maxCalls = Math.max(...keys.map(k => eps[k].calls));

  let html = '<table><thead><tr>';
  html += '<th>Endpoint</th><th>Calls</th><th>Usage</th><th>Errors</th><th>Avg (ms)</th><th>Min</th><th>Max</th><th>Status</th>';
  html += '</tr></thead><tbody>';

  keys.forEach(function(name) {
    const ep = eps[name];
    const pct = Math.round(ep.calls / maxCalls * 100);
    const barCls = ep.error_rate > 20 ? 'err' : ep.error_rate > 0 ? 'warn' : 'ok';
    const badgeCls = ep.error_rate === 0 ? 'ok' : ep.error_rate < 20 ? 'warn' : 'err';
    const badgeText = ep.error_rate === 0 ? 'Healthy' : ep.error_rate + '% errors';

    html += '<tr>';
    html += '<td style="max-width:300px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="' + name + '">' + name + '</td>';
    html += '<td style="font-weight:600">' + ep.calls + '</td>';
    html += '<td style="width:120px"><div class="bar-wrap"><div class="bar ' + barCls + '" style="width:' + pct + '%"></div></div></td>';
    html += '<td>' + ep.errors + '</td>';
    html += '<td>' + ep.avg_ms + '</td>';
    html += '<td style="color:#64748B">' + ep.min_ms + '</td>';
    html += '<td style="color:#64748B">' + ep.max_ms + '</td>';
    html += '<td><span class="badge ' + badgeCls + '">' + badgeText + '</span></td>';
    html += '</tr>';
  });

  html += '</tbody></table>';
  el.innerHTML = html;
}

loadAnalytics();
setInterval(loadAnalytics, 10000);
</script>
</body>
</html>
"""


def main():
    import uvicorn
    host = os.environ.get("AGENT_HOST", "127.0.0.1")
    port = int(os.environ.get("AGENT_TEST_PORT", "8099"))
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
