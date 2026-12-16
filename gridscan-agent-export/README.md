# gridscan-agent V2

A Python package that answers questions about the **Cardano blockchain** with live data from the
[Gridscan API](https://ada.api.gridscan.io) and technical knowledge from the **Cardano Knowledge Base API**.

**V2** adds intelligent dual-API retrieval: the agent determines whether a question needs blockchain
data (Gridscan), technical documentation (Cardano KB), or both — then retrieves, combines, and
explains using evidence from both sources.

| API | Purpose | Endpoints |
|-----|---------|-----------|
| Gridscan | Live blockchain data: transactions, blocks, addresses, staking, governance, assets | 89 |
| Cardano KB | Technical documentation: CIPs, protocol specs, developer guides, Cardano knowledge | 32 |

Use it as a web server (chat UI + JSON API), as a terminal chat, or embedded in your own Python app.

## Quick start

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

export ANTHROPIC_API_KEY=sk-ant-...
export GRIDSCAN_API_KEY=your-gridscan-key

# V2: Optional Cardano KB
export CARDANO_KB_API_ENABLED=true
export CARDANO_KB_BASE_URL=http://your-kb-host:port
export CARDANO_KB_API_KEY=ckb_your_key

uvicorn gridscan_agent.test_server:app --port 8099     # chat UI at http://localhost:8099
python -m gridscan_agent.test_cli                      # or chat in the terminal
pip install pytest pytest-asyncio && python -m pytest tests   # tests (no keys needed)
```

Without KB credentials, the agent runs in Gridscan-only mode (V1-compatible).

In your own code:

```python
from gridscan_agent import GridscanAgent

agent = GridscanAgent()                  # reads ANTHROPIC_API_KEY and GRIDSCAN_API_KEY
await agent.initialize()
result = await agent.chat("session-1", "Show me the latest block")
print(result["reply"])
```

## Documentation

- [Build and run](https://github.com/ntfreem/gridscan-api-agent/blob/main/docs/gridscan-agent/BUILD_AND_RUN.md):
  install, configuration, securing the server (`AGENT_API_KEY`), tests, troubleshooting.
- [API integration](https://github.com/ntfreem/gridscan-api-agent/blob/main/docs/gridscan-agent/API_INTEGRATION.md):
  the HTTP API, embedding the agent, `AgentConfig` settings, using it with another OpenAPI service.

## Layout

```
gridscan_agent/
├── agent.py         # orchestrator: model + tools + memory; chat()
├── spec_loader.py   # OpenAPI spec → tool definitions
├── api_client.py    # Gridscan HTTP client: auth, rate limit, call log, analytics
├── context.py       # per-session history and remembered identifiers
├── config.py        # AgentConfig and the system prompt
├── test_cli.py      # terminal chat (gridscan-agent-cli)
└── test_server.py   # FastAPI server: chat UI, analytics page, JSON API
tests/               # pytest suite (fake model and API; no keys or network)
```

## License

MIT (see `LICENSE`).
