# gridscan-agent

A Python package that answers questions about the **Cardano blockchain** with live data from the
[Gridscan API](https://ada.api.gridscan.io). Claude receives every Gridscan endpoint (89 today,
loaded from the API's OpenAPI spec) as a tool, picks the ones a question needs, calls them, and
answers from the real JSON.

Use it as a web server (chat UI + JSON API), as a terminal chat, or embedded in your own Python app.

## Quick start

From this folder:

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt            # or: pip install .   (adds the gridscan-agent-cli command)

export ANTHROPIC_API_KEY=sk-ant-...
export GRIDSCAN_API_KEY=your-gridscan-key  # free key: POST https://ada.api.gridscan.io/api/signup

uvicorn gridscan_agent.test_server:app --port 8099     # chat UI at http://localhost:8099
python -m gridscan_agent.test_cli                      # or chat in the terminal
python -m pytest tests                                 # tests (pip install pytest); no keys needed
```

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
