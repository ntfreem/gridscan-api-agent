# gridscan_agent — Cardano Intelligence Agent Module (V2)
#
# A standalone, pip-installable module that gives an AI model
# (Anthropic Claude) tool-calling access to Cardano blockchain data
# (Gridscan API) and Cardano technical knowledge (Cardano KB API).
#
# V2 adds intelligent dual-API retrieval, dynamic cross-API context
# engineering, and combined evidence-based responses.
#
# Quick start:
#   from gridscan_agent import GridscanAgent
#   agent = GridscanAgent(anthropic_api_key="sk-...", gridscan_api_key="...")
#   reply = await agent.chat("session-1", "Show me the latest block")

from gridscan_agent.agent import GridscanAgent
from gridscan_agent.config import AgentConfig, APIRegistration
from gridscan_agent.context import ConversationContext
from gridscan_agent.api_client import GridscanAPIClient
from gridscan_agent.registry import APIRegistry
from gridscan_agent.spec_loader import (
    load_openapi_spec,
    load_openapi_spec_file,
    build_tool_definitions,
    resolve_refs,
)

__all__ = [
    "GridscanAgent",
    "AgentConfig",
    "APIRegistration",
    "ConversationContext",
    "GridscanAPIClient",
    "APIRegistry",
    "load_openapi_spec",
    "load_openapi_spec_file",
    "build_tool_definitions",
    "resolve_refs",
]

__version__ = "2.0.0"
