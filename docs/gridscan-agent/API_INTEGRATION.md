# Integrate the Gridscan agent with an API

There are three ways to connect the agent to other systems:

| Option | Use it when |
|---|---|
| [A. Call the agent's HTTP API](#a-call-the-agents-http-api) | Your app is in any language and you want the agent as a separate service |
| [B. Embed it in your own Python API](#b-embed-it-in-your-own-python-api) | You already have a Python (FastAPI etc.) service and want to add auth, limits and your own routes |
| [C. Point it at a different OpenAPI API](#c-point-it-at-a-different-openapi-api) | You want the same "chat with an API" agent for a service other than Gridscan |

To install and run, see [Build and run](BUILD_AND_RUN.md) first.

---

## A. Call the agent's HTTP API

Start the server (`uvicorn gridscan_agent.test_server:app --port 8099`), then call it from your app.

### Authentication

If the server was started with `AGENT_API_KEY` set (see
[Securing the server](BUILD_AND_RUN.md#securing-the-server)), send it on every `/api/*` request
except `/api/health`:

```
X-API-Key: <the key>
```

A missing or wrong key gets `401 {"detail": "Missing or wrong X-API-Key header"}`. The examples
below read the key from the `AGENT_API_KEY` environment variable; if the server has no key, the
header is simply ignored.

### `POST /api/chat`

Request:

```json
{
  "message": "What pool is stake1u9... delegated to?",
  "session_id": "user-42"
}
```

| Field | Notes |
|---|---|
| `message` | Required, non-empty. May start with `/raw ` or be `/tools` (see [Chat commands](#chat-commands)). |
| `session_id` | Optional. Messages with the same ID share history and remembered identifiers. If you leave it empty, the server makes a new UUID and returns it; send that back to continue the conversation. Use a stable per-user or per-channel ID. |

Response (`200`):

```json
{
  "reply": "That account is delegated to pool `pool1...` ...",
  "tool_calls": [
    {
      "tool": "account_summary_api_accounts_stake_address_",
      "endpoint": "GET /api/accounts/stake1...",
      "status_code": 200,
      "duration_ms": 184,
      "success": true,
      "arguments": {"stake_address": "stake1..."}
    }
  ],
  "session_id": "user-42",
  "tokens_used": {"input": 5120, "output": 230},
  "raw_json": null
}
```

| Field | Notes |
|---|---|
| `reply` | Markdown text to show the user. Identifiers are written in full, in backticks. |
| `tool_calls` | Every Gridscan call made for this message, in order. |
| `tokens_used` | Claude input and output tokens for this message (all tool rounds). |
| `raw_json` | `null` normally. For `/raw` messages, a list of `{"tool", "endpoint", "data"}` with each complete API response. |

Errors:

| Status | When |
|---|---|
| `400` | `message` is empty |
| `401` | The server has `AGENT_API_KEY` set and the `X-API-Key` header is missing or wrong |
| `500` | Unexpected failure inside the agent |
| `200` with `reply` starting `LLM error:` | The call to Claude failed (bad key, rate limit, outage). **Check for this prefix**: the status is still 200. |

### Chat commands

| Message | Result |
|---|---|
| `/raw <question>` | `reply` is the complete API JSON in code blocks, and `raw_json` holds the parsed data. No summary. |
| `/tools` | `reply` lists every endpoint, grouped by category. Doesn't call Claude. |

### Other endpoints

| Method and path | Returns |
|---|---|
| `GET /api/health` | `{"status": "ok", "tools_loaded": 89, "initialized": true}` (tools load on the first chat) |
| `GET /api/tools` | `{"count": 89, "tools": ["account_summary_...", ...]}` |
| `GET /api/sessions` | `{"sessions": ["user-42", ...]}`: sessions active within the last hour |
| `GET /api/sessions/{id}/memory` | Identifiers the session remembers (addresses, tx and block hashes, pool IDs, last entity) |
| `DELETE /api/sessions/{id}` | Clears a session's history and memory |
| `GET /api/log` | The last 100 Gridscan calls |
| `GET /api/analytics` | Calls, errors and latency per endpoint, since the server started |

Interactive docs for all of these are at `http://localhost:8099/docs`.

### Examples

curl:

```bash
curl -s -X POST localhost:8099/api/chat -H 'Content-Type: application/json' \
  -H "X-API-Key: $AGENT_API_KEY" \
  -d '{"message": "Show me the latest block", "session_id": "demo"}'
```

Python:

```python
import os
import httpx

HEADERS = {"X-API-Key": os.environ.get("AGENT_API_KEY", "")}

def ask(message: str, session_id: str) -> str:
    r = httpx.post("http://localhost:8099/api/chat", headers=HEADERS,
                   json={"message": message, "session_id": session_id}, timeout=120)
    r.raise_for_status()
    reply = r.json()["reply"]
    if reply.startswith("LLM error:"):
        raise RuntimeError(reply)
    return reply

print(ask("Show me the latest block", "demo"))
print(ask("What transactions are in it?", "demo"))   # same session: it knows which block
```

JavaScript (Node, or a server-side route; see the note below for browsers):

```js
const res = await fetch("http://localhost:8099/api/chat", {
  method: "POST",
  headers: { "Content-Type": "application/json", "X-API-Key": process.env.AGENT_API_KEY },
  body: JSON.stringify({ message: "Show me the latest block", session_id: "demo" }),
});
const { reply, tool_calls } = await res.json();
```

Use a generous client timeout (60–120 s). One message can trigger several Gridscan calls and up to
6 Claude calls.

A browser page on another site can only call the agent if that site's origin is listed in
`AGENT_CORS_ORIGINS`. Even then, the key would be visible to anyone using that page. For a public
web app, call the agent from your app's backend instead, and keep the key there.

### Before exposing it

- Set `AGENT_API_KEY` and serve it over HTTPS (see [Securing the server](BUILD_AND_RUN.md#securing-the-server)).
- The key is shared: anyone holding it can list and read every session, and there's no per-user
  rate limit. If your users shouldn't share one key, use option B and expose only your own
  authenticated route, with the agent's server kept private.

---

## B. Embed it in your own Python API

Use one `GridscanAgent` for the whole process: it holds the tools, the rate limiter and every
session. Call `chat()` per request.

```python
import os
from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel
from gridscan_agent import GridscanAgent

agent = GridscanAgent(
    anthropic_api_key=os.environ["ANTHROPIC_API_KEY"],
    gridscan_api_key=os.environ["GRIDSCAN_API_KEY"],
)
app = FastAPI()

@app.on_event("startup")
async def startup():
    await agent.initialize()          # fetch the spec and build tools once, up front

@app.on_event("shutdown")
async def shutdown():
    await agent.close()

def current_user_id() -> str:         # replace with your real authentication
    ...

class Ask(BaseModel):
    message: str

@app.post("/cardano/ask")
async def ask(body: Ask, user_id: str = Depends(current_user_id)):
    result = await agent.chat(session_id=f"user:{user_id}", user_message=body.message)
    if result["reply"].startswith("LLM error:"):
        raise HTTPException(502, "The assistant is unavailable, try again shortly")
    return {"reply": result["reply"], "calls": len(result["tool_calls"])}
```

The same pattern works in a Discord, Telegram or Slack bot: use the channel or user ID as
`session_id` and send back `result["reply"]`.

Other methods on `GridscanAgent`:

| Method or property | Use |
|---|---|
| `await chat(session_id, message)` | Returns the dict described in option A |
| `get_session_memory(session_id)` | Identifiers the session remembers |
| `clear_session(session_id)` / `list_sessions()` | Session management |
| `api_call_log` / `api_analytics` | Gridscan call log and per-endpoint stats |
| `tool_names` / `tool_count` | The endpoints available as tools |

Things to know:

- **Concurrency:** `chat()` is fully async, so one process serves many chats at once. Avoid
  sending two messages for the *same* session at the same time: their history would interleave.
  If you run several worker processes, each has its own sessions, so route a session to one
  worker (sticky sessions) or keep one process.
- **Memory is in-process and bounded:** sessions are lost on restart. A session idle for an hour
  is forgotten, and at most 1,000 are kept (the least recently active go first). The API call log
  keeps the latest 10,000 calls; analytics still count every call. All three limits are
  `AgentConfig` settings (below).
- **Keys:** use only the keyword arguments shown, or `AgentConfig`. If `anthropic_api_key` is empty,
  the agent falls back to the `ANTHROPIC_API_KEY` environment variable.

### Configuration reference

Pass an `AgentConfig` for anything beyond the keys:

```python
from gridscan_agent import GridscanAgent, AgentConfig

agent = GridscanAgent(config=AgentConfig(
    anthropic_api_key="sk-ant-...",
    gridscan_api_key="...",
    model="claude-sonnet-4-5-20250929",   # any Anthropic model ID
    max_tokens=4096,
    temperature=0.1,
    max_requests_per_minute=50,           # Gridscan calls, across all sessions
    request_timeout=30,                   # seconds per Gridscan call
    max_context_messages=20,              # history kept per session
    max_tool_calls_per_turn=5,            # tool rounds per message
    session_ttl_seconds=3600,             # forget a session idle this long (0 = never)
    max_sessions=1000,                    # sessions kept; least recently active dropped first (0 = no limit)
    max_call_log_entries=10_000,          # recent Gridscan calls kept for the log
    excluded_endpoints=["public_signup_api_signup_post"],
    included_tags=None,                   # e.g. ["Cardano » Accounts"] to limit the tools
    system_prompt="",                     # empty = the built-in Cardano prompt
))
```

---

## C. Point it at a different OpenAPI API

The agent builds its tools from any OpenAPI 3 spec. To use it with another API, change these settings:

```python
AgentConfig(
    openapi_spec_url="https://api.example.com/openapi.json",
    gridscan_base_url="https://api.example.com",   # the base URL every path is appended to
    gridscan_api_key="...",                        # sent as the x-project-id header
    excluded_endpoints=["delete_user", ...],       # operation IDs the model must never call
    system_prompt="You are an assistant for the Example API. ALWAYS use the tools...",
)
```

Limits to plan for (these need code changes):

| Limit | Where |
|---|---|
| The API key is always sent as `x-project-id`. Other auth (Bearer, `X-API-Key`, OAuth) needs a change. | `api_client.py`, `call_tool()` |
| The model can call **every** endpoint in the spec, including POST/PUT/DELETE. Exclude anything that writes, or filter with `included_tags`. | `config.py` |
| Session memory, shortened-ID expansion and the token-decimals table recognise Cardano identifiers only. They do no harm elsewhere, but do nothing useful either. | `context.py`, `agent.py` |
| Analytics assume 89 endpoints when working out coverage. | `api_client.py`, `get_analytics()` |
| Only top-level JSON request-body fields become tool parameters. Tool names are cut to 64 characters. | `spec_loader.py` |
