# Gridscan API Agent

A chat agent that answers questions about the **Cardano blockchain** using live data from the
[Gridscan API](https://ada.api.gridscan.io). Ask it "show me the latest block" or "what has
`stake1…` been delegated to?" and it works out which Gridscan endpoints to call, calls them, and
answers from the real JSON. It never makes up on-chain data.

It is a Python package (`gridscan_agent`) that you can:

- **run on its own**, as a small web server with a chat UI and a JSON API, or as a terminal chat;
- **call over HTTP** from any other service (`POST /api/chat`, with `{message, session_id, api_key?}`: an optional `api_key` is the caller's Anthropic key for that request only, held per request and never stored or logged; without it the agent uses `ANTHROPIC_API_KEY`. The reply includes `tokens_used`, `model` and `key_source`);
- **embed** in your own Python app or API with three lines of code.

## How it works

```
 user message ──► GridscanAgent.chat(session_id, message)
                    │
                    ├─ 1. On first use, fetch Gridscan's OpenAPI spec and turn every
                    │     endpoint (89 today) into a tool the model can call
                    ├─ 2. Send the conversation + tools to Claude (via litellm)
                    ├─ 3. Claude picks endpoint(s); the agent calls Gridscan over HTTP
                    │     (rate-limited, every call logged)
                    ├─ 4. Results go back to Claude with UTC dates and token amounts
                    │     already converted, so it doesn't have to guess them
                    ├─ 5. Repeat 2–4 up to 5 rounds, then return the final answer
                    └─ 6. Remember the addresses, hashes and pool IDs seen, so
                          "show me that transaction" works in the next message
```

Main features:

- **All Gridscan endpoints as tools**: accounts, addresses, pools, epochs, transactions, assets,
  blocks, metadata, governance and network. They're loaded from the live OpenAPI spec, so new
  endpoints appear automatically.
- **`/raw <question>`** returns the complete, untouched API JSON instead of a summary.
- **`/tools`** lists every available endpoint.
- **Session memory**: full identifiers are remembered per session. Shortened ones
  (`43ab5bc9…7d6192b`, "the tx ending 92b") are resolved to the full value, never guessed.
- **Ready-made values**: Unix times get a `*_utc` date beside them, and token quantities get a
  `quantity_display` with the correct decimals.
- **Audit log and analytics** for every Gridscan call (endpoint, status, latency).

## Quick start

```bash
git clone https://github.com/ntfreem/gridscan-api-agent.git
cd gridscan-api-agent/gridscan-agent-export        # the agent lives here
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export ANTHROPIC_API_KEY=sk-ant-...        # required
export GRIDSCAN_API_KEY=your-gridscan-key  # required; see the build guide for a free key

uvicorn gridscan_agent.test_server:app --port 8099
# open http://localhost:8099
```

## Guides

| Guide | What it covers |
|---|---|
| [Build and run](docs/gridscan-agent/BUILD_AND_RUN.md) | Install, configure, run the web server or CLI, run the tests, troubleshooting |
| [API integration](docs/gridscan-agent/API_INTEGRATION.md) | Call the agent over HTTP, embed it in your own API, or point it at a different OpenAPI API |

## Repository layout

| Path | What it is |
|---|---|
| `gridscan-agent-export/` | **The agent**: a self-contained, pip-installable project. Run every agent command from here. |
| `gridscan-agent-export/gridscan_agent/` | The agent package: the code to change |
| `gridscan-agent-export/tests/` | Its tests (`python -m pytest tests`) |
| `backend/`, `frontend/` | **BitBot Pro**, the multi-tenant bot platform this agent was built inside. See [docs/BITBOT_PRO.md](docs/BITBOT_PRO.md). |
| `docs/` | These guides, plus BitBot Pro self-hosting docs |
| `design_guidelines.json` | Design spec for the BitBot Pro / BridgeBot homepage |

## Status

This is a working prototype. Before exposing the server beyond your own machine, set
`AGENT_API_KEY` (see [Securing the server](docs/gridscan-agent/BUILD_AND_RUN.md#securing-the-server)),
and read the [Known issues](docs/gridscan-agent/BUILD_AND_RUN.md#known-issues): sessions live only in memory.

## License

The agent package is MIT licensed (`gridscan-agent-export/LICENSE`). BitBot Pro code is proprietary.
