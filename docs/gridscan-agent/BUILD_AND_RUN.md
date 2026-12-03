# Build and run the Gridscan agent

This guide gets the agent running locally: as a web server with a chat UI and JSON API, or as a
terminal chat. It also covers running the tests. Every command runs from the **repository root**.

## 1. Prerequisites

| You need | Notes |
|---|---|
| Python 3.10 or newer | Tested with 3.12 |
| An Anthropic API key | From <https://console.anthropic.com>. The agent calls Claude for every message. |
| A Gridscan API key | Every data endpoint returns `401` without one. See [Get a Gridscan key](#get-a-gridscan-key). |
| Outbound HTTPS | To `ada.api.gridscan.io` and `api.anthropic.com` |

### Get a Gridscan key

Gridscan issues free keys by email. They expire after 30 days, and signup is rate-limited per IP:

```bash
curl -X POST https://ada.api.gridscan.io/api/signup \
  -H 'Content-Type: application/json' \
  -d '{"email": "you@example.com", "label": "gridscan-agent"}'
```

The key arrives by email. The agent sends it to Gridscan as the `x-project-id` header.

## 2. Install

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r gridscan-agent-export/requirements.txt
```

> Use `gridscan-agent-export/requirements.txt`, not `gridscan_agent/requirements.txt`: the latter
> is missing `litellm`, so the package fails on import. `pip install ./gridscan-agent-export`
> doesn't work yet either (its `pyproject.toml` names a build backend that doesn't exist). Until
> those are fixed, run from the repository root as shown here, so Python finds `gridscan_agent/`
> directly. See [Known issues](#known-issues).

## 3. Configure

The agent reads these environment variables:

| Variable | Required | Default | Used by |
|---|---|---|---|
| `ANTHROPIC_API_KEY` | yes | — | everything |
| `GRIDSCAN_API_KEY` | yes (in practice) | — | everything |
| `AGENT_MODEL` | no | `claude-sonnet-4-5-20250929` | web server only (the CLI uses `--model`) |
| `GRIDSCAN_BASE_URL` | no | `https://ada.api.gridscan.io` | web server only (the CLI uses `--base-url`) |
| `AGENT_TEST_PORT` | no | `8099` | `python -m gridscan_agent.test_server` only |
| `EMERGENT_LLM_KEY` | no | — | Only for the Emergent hosting platform; used only when `ANTHROPIC_API_KEY` is unset |

```bash
export ANTHROPIC_API_KEY=sk-ant-...
export GRIDSCAN_API_KEY=your-gridscan-key
```

Everything else (token limits, rate limit, history length, system prompt) is set in code through
`AgentConfig`. See the [integration guide](API_INTEGRATION.md#configuration-reference).

## 4. Run the web server

```bash
uvicorn gridscan_agent.test_server:app --port 8099
```

| URL | What it is |
|---|---|
| <http://localhost:8099/> | Chat UI |
| <http://localhost:8099/analytics> | Gridscan call analytics dashboard |
| <http://localhost:8099/docs> | FastAPI's interactive API docs |
| `http://localhost:8099/api/...` | The JSON API (see the [integration guide](API_INTEGRATION.md)) |

Check that it works:

```bash
curl -s localhost:8099/api/health
# {"status":"ok","tools_loaded":0,"initialized":false}   <- tools load on the first chat

curl -s -X POST localhost:8099/api/chat \
  -H 'Content-Type: application/json' \
  -d '{"message": "Show me the latest block", "session_id": "demo"}'
```

> **The server has no authentication, and it allows requests from any website (CORS `*`).**
> Anyone who can reach it can chat (on your Anthropic bill) and read every session's memory.
> `uvicorn` as shown binds to `127.0.0.1` only, which is safe. `python -m gridscan_agent.test_server`
> binds to `0.0.0.0` (every network interface), so use it only on a trusted network. To expose the
> agent, put it behind your own API (see the [integration guide](API_INTEGRATION.md)).

## 5. Or run the terminal chat

```bash
python -m gridscan_agent.test_cli
# options: --model, --session, --base-url, --anthropic-key, --gridscan-key
```

At the `You >` prompt, type a question, or one of these commands: `tools` (list endpoints),
`memory` (what the session remembers), `clear` (reset the session), `quit`. The `/raw <question>`
and `/tools` chat commands work here too.

> Avoid the `log` command for now: it crashes the CLI (see [Known issues](#known-issues)).

## 6. Run the tests

```bash
pip install pytest
python -m pytest tests
```

The tests use a fake API and a fake model, so they need no keys or network. There are 23, and
all pass on `main`.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `ModuleNotFoundError: No module named 'litellm'` | Installed from the wrong requirements file. Run `pip install litellm`, or use the command in step 2. |
| `ModuleNotFoundError: No module named 'gridscan_agent'` | Not running from the repository root. `cd` there first. |
| Reply text starts with `LLM error: … Missing Anthropic API Key` | `ANTHROPIC_API_KEY` isn't set in the shell that started the server. The HTTP status is still `200`. |
| Replies say the API returned `401` | `GRIDSCAN_API_KEY` is missing, wrong or expired (free keys last 30 days). |
| `address already in use` | Something else is on port 8099. Pick another with `--port`. |
| First message is slow | The first chat fetches the OpenAPI spec and builds the tools. Later messages skip this. |
| `I made several API calls but couldn't complete the analysis` | The model used all 5 tool rounds. Ask a narrower question. |

## Known issues

These are documented here so nobody is surprised. Fixes will follow in separate PRs.

1. **Packaging:** `gridscan_agent/requirements.txt` and `gridscan_agent/setup.py` omit `litellm`.
   `gridscan-agent-export/pyproject.toml` has an invalid build backend. The
   `gridscan-agent-cli` console script points at an `async` function, so it wouldn't run even
   once installed.
2. **The server handles one model call at a time.** The model call (`litellm.completion`) is
   synchronous inside `async chat()`, so the whole server waits on each one.
3. **The bundled server has no authentication**, and its CORS setting allows any origin.
4. **CLI `log` command crashes**: it reads `status_code`, but log entries use `status`.
5. **Sessions and the call log live in memory.** They grow without limit and are lost on restart.
6. **Two copies of the package**: `gridscan_agent/` and `gridscan-agent-export/gridscan_agent/`
   must be edited together.
