"""
Main agent orchestrator.

Ties together the AI model, tool definitions, API client,
and conversation context into a single chat() interface.

V2: intelligent dual-API retrieval across Gridscan (blockchain data)
and Cardano KB (technical knowledge), with dynamic cross-API context
engineering and evidence-based combined responses.

Supports two LLM backends:
  1. Emergent universal key (EMERGENT_LLM_KEY) — via litellm proxy
  2. Raw Anthropic SDK (ANTHROPIC_API_KEY) — for standalone/exported usage
"""
import asyncio
import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any

import contextvars

import litellm

from gridscan_agent.config import (
    AgentConfig,
    CARDANO_KB_INSTRUCTIONS,
    MIDNIGHT_INSTRUCTIONS,
    ROUTING_PREAMBLE,
    GRIDSCAN_PRIORITY_OPERATIONS,
    KB_PRIORITY_OPERATIONS,
)
from gridscan_agent import access
from gridscan_agent.spec_loader import load_openapi_spec, build_tool_definitions
from gridscan_agent.api_client import GridscanAPIClient
from gridscan_agent.registry import APIRegistry
from gridscan_agent.context import ConversationContext, SessionMemory
from gridscan_agent import identifiers

logger = logging.getLogger("gridscan_agent")


# --- Helpers ---

_FOLLOW_UP_PATTERNS = re.compile(
    r'(?i)^(?:and\b|also\b|what\s+about|how\s+about|tell\s+me\s+more|'
    r'can\s+you\s+(?:also|explain|show)|now\s+show|'
    r'what\s+(?:did|does|was|were|is)\s+(?:that|this|it)|'
    r'(?:this|that|the)\s+(?:same|previous|last|above))',
)


# A tool the agent handles itself: in combined (priority-subset) mode it loads an API's full tool set.
LOAD_MORE_TOOLS = "load_more_tools"
# The two APIs routing chooses between. Midnight's redemption schedule is on-chain-adjacent data, so it
# comes with Gridscan whenever Gridscan is offered (and the caller may use it).
CORE_APIS = frozenset({"gridscan", "cardano_kb"})
# Transaction and block hashes look the same (64 hex), so a pasted one is looked up to see which it is:
# GridScan's transaction endpoint first, then its block endpoint. At most this many per message.
HASH_PROBES = (("tx_hash", "/api/txs/{hash}"), ("block_hash", "/api/blocks/{hash_or_number}"))
MAX_HASH_PROBES = 3


def _load_more_tools_def(api_ids) -> dict:
    return {
        "type": "function",
        "function": {
            "name": LOAD_MORE_TOOLS,
            "description": ("Load every tool of one API when the operation you need is not in your current "
                            "tool list. Makes no API call; the tools are available on your next step."),
            "parameters": {
                "type": "object",
                "properties": {"api": {"type": "string", "enum": sorted(api_ids)}},
                "required": ["api"],
            },
        },
    }


NO_HISTORY_MESSAGE = (
    "This is a valid Cardano {label}, but it has no transactions on chain yet: GridScan has no record of it "
    "because it has never been used. Tell the user plainly that it has no transaction history (nothing received, "
    "no balance); this is not an error, so don't mention HTTP codes. If they asked about the Midnight Glacier Drop "
    "or NIGHT redemption, still check its redemption (thaw) schedule with midnight_getThawSchedule: that doesn't "
    "depend on on-chain history.")


def _unused_identifier(arguments: dict) -> dict | None:
    """The answer for a GridScan 404 on a valid address or stake address: it has never been used."""
    for name in ("address", "stake_address"):
        value = arguments.get(name) if isinstance(arguments, dict) else None
        if not isinstance(value, str):
            continue
        ident = identifiers.classify(value)
        if ident.valid and ident.kind in ("payment_address", "stake_address", "byron_address"):
            return {"no_history": True, name: value, "transactions": 0,
                    "message": NO_HISTORY_MESSAGE.format(
                        label=ident.label.removeprefix("a ").removeprefix("Cardano ").split(",")[0])}
    return None


def _is_follow_up(message: str) -> bool:
    """Detect whether a message is a conversational follow-up to previous context."""
    return bool(_FOLLOW_UP_PATTERNS.search(message.strip()))


def _get_emergent_proxy_url():
    """Get the Emergent integration proxy URL."""
    try:
        from emergentintegrations.llm.chat import get_integration_proxy_url
        return get_integration_proxy_url()
    except Exception:
        return os.environ.get("INTEGRATION_PROXY_URL", "")


# The Anthropic key sent with the current /api/chat request (BridgeBot's API Integrations key), if any.
# A ContextVar, so concurrent chats never mix keys. Used for that request only; never stored or logged.
request_api_key: contextvars.ContextVar[str] = contextvars.ContextVar("request_api_key", default="")

EVIDENCE_CONTENT_CHARS = 6000
_EVIDENCE_FIELDS = ("chunk_id", "entry_id", "instance_id", "title", "type", "kind", "data_class", "part",
                    "parts", "priority", "tags", "category")


def evidence_record(node: dict) -> dict:
    """One Knowledge Base record as returned to callers: identifiers, class, citation URL and text."""
    rec = {k: node.get(k) for k in _EVIDENCE_FIELDS if node.get(k) is not None}
    meta = node.get("metadata") if isinstance(node.get("metadata"), dict) else {}
    for k in ("tags", "priority", "category", "is_active"):     # entries carry these under metadata
        if k not in rec and meta.get(k) is not None:
            rec[k] = meta[k]
    prov = node.get("provenance") if isinstance(node.get("provenance"), dict) else {}
    cite = prov.get("citation") if isinstance(prov.get("citation"), dict) else {}
    url = prov.get("url") or prov.get("canonical_url") or cite.get("url") or node.get("url")
    if url:
        rec["url"] = url
    content = node.get("content")
    if isinstance(content, str):
        rec["content"] = content[:EVIDENCE_CONTENT_CHARS]
    scores = node.get("scores") if isinstance(node.get("scores"), dict) else {}
    if scores.get("hybrid") is not None:
        rec["score"] = scores["hybrid"]
    return rec


def collect_evidence(out: list, payload: Any) -> None:
    """Add the Knowledge Base records in an (already access-filtered) payload to `out`, once each."""
    seen = {(e.get("chunk_id"), e.get("entry_id")) for e in out}

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 6:
            return
        if isinstance(node, dict):
            if node.get("entry_id") and node.get("data_class") and isinstance(node.get("content"), str):
                key = (node.get("chunk_id"), node.get("entry_id"))
                if key not in seen:
                    seen.add(key)
                    out.append(evidence_record(node))
                return
            for v in node.values():
                walk(v, depth + 1)
        elif isinstance(node, list):
            for v in node[:50]:
                walk(v, depth + 1)

    walk(payload)


class GridscanAgent:
    """
    Cardano intelligence agent backed by Gridscan API and Cardano Knowledge Base.

    V2: intelligently selects which API(s) to consult, supports dynamic
    cross-API retrieval, and combines blockchain data with technical knowledge.

    Usage:
        agent = GridscanAgent(
            anthropic_api_key="sk-...",       # OR set ANTHROPIC_API_KEY env
            gridscan_api_key="your-key",      # OR set GRIDSCAN_API_KEY env
        )
        await agent.initialize()
        result = await agent.chat("session-1", "Show me the latest block")
        print(result["reply"])
    """

    def __init__(
        self,
        anthropic_api_key: str = "",
        gridscan_api_key: str = "",
        emergent_llm_key: str = "",
        config: AgentConfig | None = None,
    ):
        self.config = config or AgentConfig()
        if anthropic_api_key:
            self.config.anthropic_api_key = anthropic_api_key
        if gridscan_api_key:
            self.config.gridscan_api_key = gridscan_api_key

        # Resolve keys from env
        if not self.config.anthropic_api_key:
            self.config.anthropic_api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if not self.config.gridscan_api_key:
            self.config.gridscan_api_key = os.environ.get("GRIDSCAN_API_KEY", "")

        self._emergent_key = emergent_llm_key or os.environ.get("EMERGENT_LLM_KEY", "")
        self._use_emergent = bool(self._emergent_key) and not self.config.anthropic_api_key

        # V2: Multi-API registry
        self._registry = APIRegistry(self.config)

        # V1 compat: single API client (used when registry isn't initialized)
        self._api = GridscanAPIClient(
            base_url=self.config.gridscan_base_url,
            api_key=self.config.gridscan_api_key,
            timeout=self.config.request_timeout,
            max_per_minute=self.config.max_requests_per_minute,
            max_log_entries=self.config.max_call_log_entries,
        )
        self._context = ConversationContext(
            max_messages=self.config.max_context_messages,
            session_ttl_seconds=self.config.session_ttl_seconds,
            max_sessions=self.config.max_sessions,
        )
        self._tools: list[dict] = []
        self._tools_openai_format: list[dict] = []
        self._tools_anthropic_format: list[dict] = []
        self._tool_map: dict[str, dict] = {}
        self._v2_mode = False  # True when multi-API registry is active
        self._initialized = False
        self._init_lock = asyncio.Lock()

    async def initialize(self):
        """Load the OpenAPI spec and build tool definitions. Safe to call more than once, and from
        concurrent chats: the first caller loads the tools while the others wait for it."""
        if self._initialized:
            return
        async with self._init_lock:
            if not self._initialized:
                await self._load_tools()

    async def _load_tools(self):
        # V2: Try multi-API registry first
        try:
            summary = await self._registry.initialize()
            total_tools = sum(e["tools_loaded"] for e in summary.values())
            # Multi-API mode only when at least two APIs really loaded tools: an API that failed to
            # load would otherwise be routed to with no tools to call.
            # Midnight's single redemption tool only joins a multi-API setup; it does not make one.
            if sum(1 for k, e in summary.items() if k in CORE_APIS and e["tools_loaded"] > 0) > 1:
                # Multi-API mode active
                self._v2_mode = True
                self._tools = self._registry.all_tools
                self._tool_map = {t["name"]: t for t in self._tools}
                self._rebuild_tool_formats(self._tools)
                logger.info(f"V2 mode: {len(summary)} APIs, {len(self._tools)} total tools")
                for api_id, info in summary.items():
                    logger.info(f"  {api_id}: {info['tools_loaded']} tools, spec={info['spec_source']}")
                self._initialized = True
                return
        except Exception as e:
            logger.warning(f"V2 registry init failed ({e}), falling back to V1 single-API mode")

        # V1 fallback: single Gridscan API
        logger.info(f"Loading OpenAPI spec from {self.config.openapi_spec_url}")
        spec = await asyncio.to_thread(load_openapi_spec, self.config.openapi_spec_url)

        self._tools = build_tool_definitions(
            spec,
            excluded_operations=self.config.excluded_endpoints,
            included_tags=self.config.included_tags,
        )
        self._tool_map = {t["name"]: t for t in self._tools}
        self._rebuild_tool_formats(self._tools)

        self._initialized = True
        backend = "emergent/litellm" if self._use_emergent else "anthropic SDK"
        logger.info(f"V1 mode: Loaded {len(self._tools)} tools | LLM backend: {backend}")

    def _rebuild_tool_formats(self, tools: list[dict]):
        """Build OpenAI and Anthropic format tool lists from internal tool defs."""
        self._tools_openai_format = []
        self._tools_anthropic_format = []
        for tool in tools:
            self._tools_openai_format.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"],
                },
            })
            self._tools_anthropic_format.append({
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["input_schema"],
            })

    def _build_system_prompt(self, session_id: str, selected_apis: set[str] | None = None,
                            priority_mode: bool = False) -> str:
        base = self.config.system_prompt
        # V2: Add routing preamble and KB instructions when multi-API
        if self._v2_mode:
            preamble = ROUTING_PREAMBLE
            if selected_apis and "cardano_kb" in selected_apis:
                preamble += CARDANO_KB_INSTRUCTIONS
            if selected_apis and "midnight" in selected_apis:
                preamble += MIDNIGHT_INSTRUCTIONS
            base = preamble + "\n\n" + base
            # Tool hierarchy note: when using priority subset, tell the model more are available
            if priority_mode:
                base += (
                    "\n\nNOTE: You are currently seeing a focused subset of the most commonly needed tools "
                    f"from both Gridscan and the Cardano Knowledge Base. If the operation you need is not in "
                    f"the list, call {LOAD_MORE_TOOLS} with the API's id first; its full tool set is then "
                    f"available. Never call a tool that is not in your list."
                )
        memory = self._context.get_memory(session_id)
        ctx_summary = memory.get_context_summary()
        return f"{base}\n\n## Current Session Context\n{ctx_summary}"

    # ---- V2: Intelligent API Routing ----

    # Fast-path deterministic patterns — these are unambiguous and don't need LLM classification
    _GRIDSCAN_DETERMINISTIC = re.compile(
        r'(?i)(?:'
        r'addr1[a-z0-9]{50}'         # Payment address
        r'|stake1[a-z0-9]{50}'       # Stake address
        r'|pool1[a-z0-9]{50}'        # Pool ID
        r'|drep1[a-z0-9]{50}'        # DRep ID
        r'|\b[a-f0-9]{64}\b'         # 64-char hex hash
        r'|(?:current|latest|recent|last)\s+(?:(?:cardano|network|mainnet|chain)\s+)?(?:epoch|block|slot)'  # Live data
        r'|(?:balance|utxo|delegation)\s+(?:of|for)\b'
        r'|show\s+me\s+(?:the\s+)?(?:transaction|tx|block|address|balance)'
        # Live network figures asked for without an identifier
        r'|\b(?:(?:current|latest)\s+)?ada\s+price\b|\bprice\s+of\s+ada\b|\b(?:current|latest)\s+price\b'
        r'|\btreasury\s+(?:balance|size|amount|holdings?)\b|\b(?:in|of)\s+the\s+(?:cardano\s+)?treasury\s+(?:right\s+)?now\b'
        r'|\b(?:current|latest)\s+(?:cardano\s+)?treasury\b|\bhow\s+much\s+(?:ada\s+)?is\s+in\s+the\s+(?:cardano\s+)?treasury\b'
        r'|\b(?:(?:current|latest)\s+)?(?:circulating|current|total)\s+(?:ada\s+)?supply\b'
        r'|\b(?:(?:current|latest)\s+)?total\s+(?:active\s+|live\s+|delegated\s+)?stake\b'
        r'|\b(?:current|latest)\s+(?:protocol\s+|governance\s+|network\s+)?parameters?\b'
        r'|\b(?:current|latest)\s+(?:\w+\s+){0,2}thresholds?\b'
        r')'
    )

    _KB_DETERMINISTIC = re.compile(
        r'(?i)(?:'
        r'cip[\s-]?\d+'                           # CIP reference
        r'|what\s+is\s+(?:a|an)\s+\w+'            # "what is a DRep": a concept
        r'|how\s+(?:does|do)\s+(?:the\s+|an?\s+)?\w+\s+work'  # "how does (the) staking work"
        r'|(?:explain|describe)\s+(?:the\s+)?(?:eutxo|plutus|marlowe|ouroboros|shelley|byron|conway|babbage|alonzo|allegra|mary)'
        r'|documentation\s+(?:about|on|for)'
        r'|technical\s+(?:specification|note|guide)\b'
        r')'
    )

    # "what is the X" is a concept question ("what is the eUTXO model") or a data question ("what is
    # the latest block", "what is the balance of addr1..."). It only counts for the KB when nothing
    # in the message points at live data.
    _KB_WEAK = re.compile(r'(?i)what\s+is\s+the\s+\w+')

    _BOTH_DETERMINISTIC = re.compile(
        r'(?i)(?:'
        r'explain\s+(?:this|the|that)\s+(?:transaction|block|governance|proposal|delegation|vote|stake)'
        r'|(?:show|get)\s+.*\band\b\s+explain'
        r'|explain\s+.*\band\b\s+(?:show|get)'
        r'|what\s+does\s+(?:this|that)\s+(?:transaction|block|vote|proposal)\s+mean'
        r')'
    )

    # LLM classification prompt — lightweight single-shot classification, not an agent loop
    _ROUTE_CLASSIFICATION_PROMPT = """Classify this user message into exactly one routing category for a Cardano blockchain assistant.

The assistant has two data sources:
1. GRIDSCAN — live blockchain data: transactions, blocks, epochs, addresses, stake accounts, pools, delegation, rewards, governance votes, DReps, assets, network stats, and the Midnight Glacier Drop NIGHT redemption (thaw) schedule of an address
2. KNOWLEDGE_BASE — technical documentation: CIPs, protocol specs, developer guides, Cardano concepts, staking/governance/eUTXO explanations, Plutus/Marlowe smart contracts

Categories:
- GRIDSCAN_ONLY — needs only live blockchain data (account lookups, transaction details, current epoch, balances, actual rewards, real on-chain state)
- KB_ONLY — needs only technical documentation (concept explanations, how things work, CIP details, protocol mechanics, development guides)
- BOTH — needs live data AND documentation together (e.g. "explain this transaction", "show my rewards and explain how they're calculated", combined data+knowledge questions)
- NONE — greetings, meta questions, or requests that need neither API

{session_context}

Reply with ONLY the category name, nothing else."""

    async def _classify_with_llm(self, message: str, session_id: str) -> str:
        """Use a lightweight LLM call to classify ambiguous routing.

        Returns one of: 'gridscan', 'cardano_kb', 'both', 'none'.
        Falls back to 'both' on any error (safe default).
        """
        memory = self._context.get_memory(session_id) if self._context.has_session(session_id) else None
        session_ctx = ""
        if memory:
            apis_in_session = set()
            if memory.tx_hashes or memory.stake_addresses or memory.pool_ids or memory.block_hashes:
                apis_in_session.add("gridscan")
            if memory.kb_entry_ids or memory.kb_chunk_ids or memory.kb_concepts:
                apis_in_session.add("cardano_kb")
            if apis_in_session:
                ctx_parts = []
                if "gridscan" in apis_in_session:
                    ctx_parts.append("Previous conversation involved blockchain data lookups.")
                if "cardano_kb" in apis_in_session:
                    ctx_parts.append("Previous conversation involved knowledge base queries.")
                session_ctx = "Session context: " + " ".join(ctx_parts)

        prompt = self._ROUTE_CLASSIFICATION_PROMPT.format(
            session_context=session_ctx if session_ctx else "No previous session context."
        )

        try:
            params = {
                "messages": [
                    {"role": "system", "content": prompt},
                    {"role": "user", "content": message},
                ],
                # Claude 5.x models always think (adaptively) before answering, and the thinking
                # counts toward max_tokens: with 20 the answer never fit and every classification
                # fell back to "both". Only the tokens used are billed (typically 5-200 here).
                "max_tokens": 1024,
                "temperature": 0,
                "drop_params": True,
            }

            request_key = request_api_key.get()
            if self._use_emergent and not request_key:
                proxy_url = _get_emergent_proxy_url()
                params["model"] = self.config.model
                params["api_key"] = self._emergent_key
                params["api_base"] = proxy_url + "/llm"
                params["custom_llm_provider"] = "openai"
            else:
                params["model"] = f"anthropic/{self.config.model}"
                params["api_key"] = request_key or self.config.anthropic_api_key

            response = await litellm.acompletion(**params)
            classification = response.choices[0].message.content.strip().upper()

            mapping = {
                "GRIDSCAN_ONLY": "gridscan",
                "KB_ONLY": "cardano_kb",
                "BOTH": "both",
                "NONE": "none",
            }
            result = mapping.get(classification, "both")
            logger.info(f"LLM routing classification: '{message[:60]}...' → {result}")
            return result

        except Exception as e:
            logger.warning(f"LLM routing classification failed ({e}), defaulting to 'both'")
            return "both"

    async def _route_request(self, message: str, session_id: str) -> set[str]:
        """Determine which API(s) to consult for this request.

        Uses a three-tier strategy:
        1. Config-forced modes (bypass all classification)
        2. Deterministic fast-path for unambiguous patterns (no LLM call)
        3. LLM-guided classification for ambiguous/complex queries

        Returns a set of api_ids: {'gridscan'}, {'cardano_kb'}, or {'gridscan', 'cardano_kb'}.
        """
        # Tier 0: Config-forced modes
        routing_mode = self.config.routing_mode
        if routing_mode == "gridscan_only":
            return {"gridscan"}
        if routing_mode == "cardano_kb_only":
            return {"cardano_kb"}
        if routing_mode == "both":
            return {"gridscan", "cardano_kb"}

        # Only route if we actually have both APIs
        available = ({a for a in self._registry.api_ids if self._registry.get_tools(a)} & CORE_APIS) if self._v2_mode else {"gridscan"}
        if len(available) < 2:
            return available

        msg = message.strip()

        # Tier 1: Deterministic fast-path — unambiguous patterns
        both_match = bool(self._BOTH_DETERMINISTIC.search(msg))
        if both_match:
            logger.info(f"Routing (deterministic): BOTH — '{msg[:60]}'")
            return {"gridscan", "cardano_kb"}

        gs_spans = [m.span() for m in self._GRIDSCAN_DETERMINISTIC.finditer(msg)]
        gs_match = bool(gs_spans)
        # "what is the X" counts for the KB unless it is the data request itself ("what is the latest
        # block"); a separate concept clause next to a data request makes the message ambiguous.
        weak = any(not any(s < ge and gs < e for gs, ge in gs_spans)
                   for s, e in (m.span() for m in self._KB_WEAK.finditer(msg)))
        kb_strong = bool(self._KB_DETERMINISTIC.search(msg))

        if gs_match and not (kb_strong or weak):
            logger.info(f"Routing (deterministic): GRIDSCAN — '{msg[:60]}'")
            return {"gridscan"}

        # A weak "what is the X" match alone is not enough to drop Gridscan ("what is the ADA price?"
        # is live data); only a strong KB pattern routes to the KB deterministically.
        if kb_strong and not gs_match:
            logger.info(f"Routing (deterministic): KB — '{msg[:60]}'")
            return {"cardano_kb"}

        # Both deterministic patterns matched — still ambiguous, fall through to LLM
        # Neither matched — also ambiguous, fall through to LLM

        # Check follow-up with session context first (cheap, no LLM needed)
        memory = self._context.get_memory(session_id) if self._context.has_session(session_id) else None
        if _is_follow_up(msg) and memory:
            last_api = memory.last_api_consulted
            if last_api:
                logger.info(f"Routing (follow-up): {last_api} — '{msg[:60]}'")
                return {last_api} if last_api != "both" else {"gridscan", "cardano_kb"}

        # Tier 2: LLM-guided classification for ambiguous queries
        classification = await self._classify_with_llm(msg, session_id)

        if classification == "gridscan":
            return {"gridscan"}
        elif classification == "cardano_kb":
            return {"cardano_kb"}
        elif classification == "none":
            # No retrieval needed — present both so the model can decide at tool-call time
            return {"gridscan", "cardano_kb"}
        else:  # "both" or any fallback
            return {"gridscan", "cardano_kb"}

    def _with_companion_apis(self, selected: set[str], acc) -> set[str]:
        """Gridscan brings the Midnight redemption schedule along, when it is loaded and the caller may use it."""
        selected = set(selected)
        if ("gridscan" in selected and self._registry.get_tools("midnight")
                and (acc is None or "midnight" in acc.apis)):
            selected.add("midnight")
        return selected

    def _get_tools_for_apis(self, api_ids: set[str], priority_only: bool = False) -> tuple[list[dict], list[dict]]:
        """Get tool lists (internal + OpenAI format) for the selected APIs.

        When priority_only=True (used for combined "both" routing), returns only the
        high-priority subset of each API's tools to reduce context token usage.
        The full set remains accessible via dynamic expansion in the agent loop.
        """
        tools = []
        oai_tools = []
        for api_id in api_ids:
            api_tools = self._registry.get_tools(api_id)
            if priority_only:
                priority_ops = (
                    GRIDSCAN_PRIORITY_OPERATIONS if api_id == "gridscan"
                    else KB_PRIORITY_OPERATIONS if api_id == "cardano_kb"
                    else set()
                )
                if priority_ops:
                    api_tools = [t for t in api_tools if t.get("_operation_id") in priority_ops]
            tools.extend(api_tools)
            for t in api_tools:
                oai_tools.append({
                    "type": "function",
                    "function": {
                        "name": t["name"],
                        "description": t["description"],
                        "parameters": t["input_schema"],
                    },
                })
        return tools, oai_tools

    def _partial_reference_note(self, session_id: str, message: str) -> str:
        """Resolve "the tx ending 92b" / "43ab5bc9...7d6192b" to full identifiers the session
        knows, so the model uses the real value instead of guessing one."""
        refs = self._context.resolve_partial_references(session_id, message)
        if not refs:
            return ""
        lines = ["", "", "## Partial identifiers in this message"]
        for r in refs:
            m = r["matches"]
            if len(m) == 1:
                lines.append(f'- "{r["written"]}" is {m[0]["kind"]} {m[0]["value"]} (from {m[0]["source"]}). Use this full value.')
            elif m:
                lines.append(f'- "{r["written"]}" matches {len(m)} remembered identifiers: '
                             + ", ".join(x["value"] for x in m[:5]) + (" …" if len(m) > 5 else "")
                             + ". Use them only if the user means all of them; otherwise ask which one.")
            else:
                lines.append(f'- "{r["written"]}" matches nothing remembered in this session. Do not guess the rest of it: '
                             "call the endpoint that listed it again (for example the address's transactions) and find "
                             "the full value there, or ask the user for it.")
        return "\n".join(lines)

    def _gridscan_get_tool(self, path: str) -> tuple[Any, dict | None]:
        """(client, tool_def) for GridScan's GET endpoint at path, or (None, None) when it isn't loaded."""
        tools = self._registry.get_tools("gridscan") if self._v2_mode else self._tools
        for t in tools:
            if t.get("_path") == path and t.get("_method") == "GET":
                client = self._registry.get_client("gridscan") if self._v2_mode else self._api
                return client, t
        return None, None

    async def _probe_hash(self, value: str) -> tuple[str | None, str]:
        """What a 64-hex hash is on chain: ("tx_hash" | "block_hash", how it was found), or (None, why not)."""
        tried = False
        for kind, path in HASH_PROBES:
            client, tool = self._gridscan_get_tool(path)
            if not client:
                continue
            tried = True
            param = re.search(r"\{(\w+)\}", path).group(1)
            r = await client.call_tool(tool, {param: value})
            if r.get("success"):
                return kind, f"GET {path}"
            if r.get("status_code") not in (400, 404):
                return None, f"not looked up: GridScan returned HTTP {r.get('status_code')}"
        if not tried:
            return None, "not looked up: GridScan isn't available"
        return None, ("GridScan has no transaction or block with this hash: it may be from a testnet, not on "
                      "chain yet, or mistyped")

    async def identify(self, text: str, session_id: str | None = None, probe: bool = True) -> list:
        """The identifiers in text, each saying what it really is. A valid 64-hex hash is looked up
        (transaction, then block) when the caller may use GridScan; what a lookup settles is
        remembered for the session, so the same hash isn't looked up twice."""
        idents = identifiers.find_identifiers(text)
        memory = self._context.get_memory(session_id) if session_id else None
        acc = access.current.get()
        can_probe = probe and (acc is None or "gridscan" in acc.apis)
        probes = 0
        for ident in idents:
            if ident.kind != "hash" or not ident.valid:
                continue
            known = memory.checked_hashes.get(ident.value) if memory else None
            if not known and memory and memory.seen_as_block_hash(ident.value):
                known = "block_hash"
            if known:
                ident.kind = known
                continue
            if not can_probe or probes >= MAX_HASH_PROBES:
                ident.details["lookup"] = "not looked up, so which one it is isn't known"
                continue
            probes += 1
            try:
                kind, how = await self._probe_hash(ident.value)
            except Exception as e:
                kind, how = None, f"not looked up: {type(e).__name__}"
            if kind:
                ident.kind = kind
                ident.details["found_by"] = how
                if memory:
                    memory.set_hash_kind(ident.value, kind)
            else:
                ident.details["lookup"] = how
        return idents

    async def _identifier_note(self, session_id: str, message: str) -> str:
        """What each identifier in the user's message really is, for the system prompt ("" if none)."""
        try:
            return identifiers.note(await self.identify(message, session_id))
        except Exception as e:
            logger.warning(f"Identifier check failed: {type(e).__name__}: {e}")
            return ""

    def _build_litellm_params(self, messages: list, system_prompt: str, tools: list[dict] | None = None) -> dict:
        """Build the litellm.acompletion() params for either Emergent or raw Anthropic."""
        full_messages = [{"role": "system", "content": system_prompt}] + messages

        # Use provided tools or fall back to all tools
        active_tools = tools if tools is not None else self._tools_openai_format

        params = {
            "messages": full_messages,
            "tools": active_tools,
            "tool_choice": "auto",
            "max_tokens": self.config.max_tokens,
            "temperature": self.config.temperature,
            # Newer models (Claude 5.x) accept only the default temperature: litellm drops it for
            # them instead of failing every chat, and still sends it to models that take it.
            "drop_params": True,
        }

        request_key = request_api_key.get()
        if self._use_emergent and not request_key:
            proxy_url = _get_emergent_proxy_url()
            params["model"] = self.config.model
            params["api_key"] = self._emergent_key
            params["api_base"] = proxy_url + "/llm"
            params["custom_llm_provider"] = "openai"
        else:
            params["model"] = f"anthropic/{self.config.model}"
            params["api_key"] = request_key or self.config.anthropic_api_key

        return params

    # Assets whose decimals the API doesn't return (its "metadata" is null for them). Source: the
    # Cardano Token Registry (tokens.cardano.org). Lovelace is ADA with 6 decimals.
    KNOWN_ASSETS = {
        "lovelace": ("ADA", 6),
        "0691b2fecca1ac4f53cb6dfb00b7013e561d1f34403b957cbb5af1fa4e49474854": ("NIGHT", 6),
    }

    @staticmethod
    def _display(quantity: int, decimals: int, ticker: str) -> str:
        whole, frac = divmod(abs(quantity), 10 ** decimals)
        sign = "-" if quantity < 0 else ""
        text = f"{sign}{whole:,}" + (f".{frac:0{decimals}d}" if decimals else "")
        return f"{text} {ticker}".strip()

    @classmethod
    def _with_amounts(cls, data: Any, known: dict | None = None) -> Any:
        """A copy of an API response where each raw token quantity whose decimals are known gets
        "quantity_display" ("46,832.755610 NIGHT") plus "asset_ticker" and "asset_decimals", so the
        model never guesses decimals. Decimals come from the response's own registry metadata,
        else KNOWN_ASSETS. The /raw payload is left as it is."""
        known = cls.KNOWN_ASSETS if known is None else known
        if isinstance(data, list):
            return [cls._with_amounts(v, known) for v in data]
        if not isinstance(data, dict):
            return data
        out = {key: cls._with_amounts(value, known) for key, value in data.items()}
        unit = data.get("unit") or data.get("asset")
        quantity = data.get("quantity")
        if isinstance(unit, str) and "quantity_display" not in data and (
                isinstance(quantity, int) and not isinstance(quantity, bool)
                or isinstance(quantity, str) and quantity.lstrip("-").isdigit()):
            meta = data.get("metadata") if isinstance(data.get("metadata"), dict) else {}
            decimals, ticker = meta.get("decimals"), meta.get("ticker") or meta.get("name")
            if not isinstance(decimals, int) or isinstance(decimals, bool):
                decimals = None
            if decimals is None and unit in known:
                ticker, decimals = known[unit]
            if decimals is not None and 0 <= decimals <= 18:
                ticker = ticker or ""
                out["quantity_display"] = cls._display(int(quantity), decimals, ticker)
                out["asset_ticker"], out["asset_decimals"] = ticker, decimals
        return out

    @staticmethod
    def _with_utc_times(data: Any) -> Any:
        """A copy of an API response with "<key>_utc" added next to every Unix time in seconds
        (``time``, ``block_time``, ``start_time``...), so the model reads dates instead of
        converting timestamps itself, which it gets wrong. The /raw payload is left as it is."""
        if isinstance(data, list):
            return [GridscanAgent._with_utc_times(v) for v in data]
        if not isinstance(data, dict):
            return data
        out = {}
        for key, value in data.items():
            out[key] = GridscanAgent._with_utc_times(value)
            if (key == "time" or key.endswith("_time")) and f"{key}_utc" not in data:
                seconds = value if isinstance(value, int) and not isinstance(value, bool) else (
                    int(value) if isinstance(value, str) and value.isdigit() else None)
                if seconds is not None and 1_000_000_000 <= seconds <= 4_102_444_800:
                    out[f"{key}_utc"] = datetime.fromtimestamp(seconds, timezone.utc).strftime(
                        "%Y-%m-%d %H:%M:%S UTC")
        return out

    async def _execute_tool(self, tool_name: str, arguments: dict | str) -> tuple[str, Any, dict]:
        """Execute a single tool call.

        V2: Routes to the correct API client based on tool registration.

        Returns ``(result_text, payload, call)``: ``result_text`` is what the model sees (capped
        at 50,000 characters to protect its context); ``payload`` is the complete API response,
        never truncated, for /raw output; ``call`` describes this call (endpoint, status_code,
        duration_ms, success, api_id)."""
        tool_def = self._tool_map.get(tool_name)
        if not tool_def:
            payload = {"error": True, "message": f"Unknown tool: {tool_name}. It does not exist: use only the tools "
                                                 f"you were given (or {LOAD_MORE_TOOLS}, if offered); never guess names."}
            call = {"endpoint": tool_name, "status_code": 0, "duration_ms": 0, "success": False, "api_id": "unknown"}
            return json.dumps(payload), payload, call

        # Arguments might be a JSON string
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}

        # V2: Route to correct client
        api_id = tool_def.get("_api_id") or "gridscan"  # V1 tools carry an empty _api_id
        if self._v2_mode:
            resolved = self._registry.resolve_tool(tool_name)
            if resolved:
                client, _ = resolved
            else:
                client = self._api
        else:
            client = self._api

        logger.info(f"Tool call: [{api_id}] {tool_name}({json.dumps(arguments)[:200]})")
        result = await client.call_tool(tool_def, arguments)
        call = {
            "endpoint": result.get("endpoint", tool_name),
            "status_code": result.get("status_code", 0),
            "duration_ms": result.get("duration_ms", 0),
            "success": bool(result.get("success")),
            "api_id": api_id,
        }

        if result["success"]:
            payload = result["data"]
        else:
            payload = {
                "error": True,
                "status_code": result["status_code"],
                "message": result["data"],
            }

        if api_id == "gridscan" and call["status_code"] == 404 and (unused := _unused_identifier(arguments)):
            # GridScan has no record of an address that has never been used: that's an answer, not an error.
            payload = unused
            call["success"] = True
            call["no_history"] = True

        # V2: Only apply Gridscan-specific preprocessing to Gridscan results
        if api_id == "gridscan":
            result_text = json.dumps(self._with_amounts(self._with_utc_times(payload)), indent=2, default=str)
        else:
            # KB results: pass through without blockchain-specific transforms
            result_text = json.dumps(payload, indent=2, default=str)

        # Cap what the model sees; the complete payload is still returned for /raw output.
        if len(result_text) > 50000:
            result_text = result_text[:50000] + "\n... (truncated)"

        return result_text, payload, call

    async def chat(self, session_id: str, user_message: str) -> dict[str, Any]:
        """
        Process a user message and return the agent's response.

        V2: Intelligently routes requests to Gridscan, Cardano KB, or both.

        Commands:
            /raw <query>  — returns complete unformatted JSON from API calls
            /tools        — lists all available tool names

        Returns:
            {
                "reply": str,
                "tool_calls": list,
                "session_id": str,
                "tokens_used": dict,
                "raw_json": list | None,
                "apis_used": list,       # V2: which APIs were consulted
            }
        """
        if not self._initialized:
            await self.initialize()

        # --- Handle /tools command ---
        stripped = user_message.strip()
        if stripped.lower() == "/tools":
            if self._v2_mode:
                lines = []
                for api_id in self._registry.api_ids:
                    api_tools = self._registry.get_tools(api_id)
                    entry = self._registry.get_api(api_id)
                    name = entry.registration.name if entry else api_id
                    by_tag: dict[str, list] = {}
                    for t in api_tools:
                        tag = t.get("_tags", ["Other"])[0] if t.get("_tags") else "Other"
                        by_tag.setdefault(tag, []).append(t["name"])
                    lines.append(f"\n**{name}** ({len(api_tools)} endpoints)\n")
                    for tag in sorted(by_tag):
                        lines.append(f"**{tag}** ({len(by_tag[tag])})")
                        for tname in by_tag[tag]:
                            lines.append(f"  `{tname}`")
            else:
                by_tag = {}
                for t in self._tools:
                    tag = t.get("_tags", ["Other"])[0] if t.get("_tags") else "Other"
                    by_tag.setdefault(tag, []).append(t["name"])
                lines = [f"**{len(self._tools)} available endpoints:**\n"]
                for tag in sorted(by_tag):
                    lines.append(f"\n**{tag}** ({len(by_tag[tag])})")
                    for name in by_tag[tag]:
                        lines.append(f"  `{name}`")
            return {
                "reply": "\n".join(lines),
                "tool_calls": [],
                "session_id": session_id,
                "tokens_used": {"input": 0, "output": 0},
                "raw_json": None,
                "apis_used": [],
            }

        # --- Handle /raw command ---
        raw_mode = False
        actual_message = stripped
        if stripped.lower().startswith("/raw"):
            raw_mode = True
            actual_message = stripped[4:].strip()
            if not actual_message:
                return {
                    "reply": "Usage: `/raw <your question>`\nExample: `/raw show me the latest block`",
                    "tool_calls": [],
                    "session_id": session_id,
                    "tokens_used": {"input": 0, "output": 0},
                    "raw_json": None,
                    "apis_used": [],
                }

        self._context.add_user_message(session_id, actual_message)

        # V2: Route to appropriate API(s)
        if self._v2_mode:
            selected_apis = await self._route_request(actual_message, session_id)
            acc = access.current.get()
            if acc is not None:
                # The caller's limits (access.py) win over routing: never offer an API it may not use.
                selected_apis = (set(selected_apis) & acc.apis) or set(acc.apis)
            selected_apis = self._with_companion_apis(selected_apis, acc)
            # Tool hierarchy: use priority subset for combined routing to reduce token overhead
            use_priority = len(selected_apis & CORE_APIS) > 1
            active_tools, active_oai_tools = self._get_tools_for_apis(selected_apis, priority_only=use_priority)
            if use_priority:
                active_oai_tools.append(_load_more_tools_def(selected_apis & CORE_APIS))
            # Build a focused tool_map for this request
            active_tool_map = {t["name"]: t for t in active_tools}
        else:
            selected_apis = {"gridscan"}
            use_priority = False
            active_tools = self._tools
            active_oai_tools = self._tools_openai_format
            active_tool_map = self._tool_map

        apis_actually_used: set[str] = set()

        # Fixed lookups (/raw) name exactly the calls to make, so they get no identifier check.
        id_note = "" if raw_mode else await self._identifier_note(session_id, actual_message)
        system_prompt = self._build_system_prompt(session_id, selected_apis, priority_mode=use_priority)
        system_prompt += self._partial_reference_note(session_id, actual_message) + id_note
        if raw_mode:
            system_prompt += "\n\nIMPORTANT: The user wants RAW JSON output. After calling the API, return the COMPLETE unformatted JSON response in a code block. Do NOT summarize, do NOT omit any fields, do NOT add commentary. Just the raw JSON."

        tool_calls_made = []
        evidence: list[dict] = []          # Knowledge Base records retrieved this turn, for attribution
        raw_json_responses = [] if raw_mode else None
        total_input_tokens = 0
        total_output_tokens = 0

        # Build messages in OpenAI format for litellm
        raw_messages = self._context.get_messages(session_id)
        oai_messages = []
        for msg in raw_messages:
            if msg["role"] == "user":
                if isinstance(msg["content"], str):
                    oai_messages.append({"role": "user", "content": msg["content"]})
                elif isinstance(msg["content"], list):
                    for item in msg["content"]:
                        if isinstance(item, dict) and item.get("type") == "tool_result":
                            oai_messages.append({
                                "role": "tool",
                                "tool_call_id": item["tool_use_id"],
                                "content": item["content"],
                            })
            elif msg["role"] == "assistant":
                if isinstance(msg["content"], str):
                    oai_messages.append({"role": "assistant", "content": msg["content"]})
                elif isinstance(msg["content"], list):
                    tool_calls_in_msg = []
                    text_parts = []
                    for block in msg["content"]:
                        if hasattr(block, "type") and block.type == "tool_use":
                            tool_calls_in_msg.append({
                                "id": block.id,
                                "type": "function",
                                "function": {
                                    "name": block.name,
                                    "arguments": json.dumps(block.input),
                                },
                            })
                        elif hasattr(block, "text"):
                            text_parts.append(block.text)
                    am = {"role": "assistant", "content": "\n".join(text_parts) if text_parts else None}
                    if tool_calls_in_msg:
                        am["tool_calls"] = tool_calls_in_msg
                    oai_messages.append(am)

        # V2: Track whether we should expand to the other API
        expanded_once = False

        for iteration in range(self.config.max_tool_calls_per_turn + 1):
            params = self._build_litellm_params(oai_messages, system_prompt, active_oai_tools)

            try:
                response = await litellm.acompletion(**params)
            except Exception as e:
                logger.error(f"LLM call failed: {e}")
                return {
                    "reply": f"LLM error: {str(e)}",
                    "tool_calls": tool_calls_made,
                    "session_id": session_id,
                    "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
                    "model": self.config.model,
                    "key_source": "request" if request_api_key.get() else "operator",
                    "raw_json": raw_json_responses,
                    "apis_used": sorted(apis_actually_used),
                    "evidence": evidence,
                }

            # Token usage
            if hasattr(response, "usage") and response.usage:
                total_input_tokens += getattr(response.usage, "prompt_tokens", 0)
                total_output_tokens += getattr(response.usage, "completion_tokens", 0)

            choice = response.choices[0]
            message = choice.message

            if message.tool_calls:
                assistant_msg = {
                    "role": "assistant",
                    "content": message.content or "",
                    "tool_calls": [{
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments,
                        },
                    } for tc in message.tool_calls],
                }
                oai_messages.append(assistant_msg)

                for tc in message.tool_calls:
                    tool_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments) if isinstance(tc.function.arguments, str) else tc.function.arguments
                    except json.JSONDecodeError:
                        args = {}

                    if tool_name == LOAD_MORE_TOOLS and self._v2_mode:
                        wanted = args.get("api") if isinstance(args, dict) else None
                        if wanted in selected_apis:
                            have = {t["function"]["name"] for t in active_oai_tools}
                            more, more_oai = self._get_tools_for_apis({wanted}, priority_only=False)
                            added = [o for o in more_oai if o["function"]["name"] not in have]
                            active_oai_tools = active_oai_tools + added
                            active_tool_map.update({t["name"]: t for t in more})
                            note = f"Loaded {len(added)} more {wanted} tools; they are available now."
                            logger.info(f"{LOAD_MORE_TOOLS}: loaded {len(added)} more {wanted} tools")
                        else:
                            note = f"Unknown api {wanted!r}; use one of: {', '.join(sorted(selected_apis))}."
                        oai_messages.append({"role": "tool", "tool_call_id": tc.id, "content": note})
                        continue

                    # V2: Update active_tool_map if this tool is from an expanded set
                    if tool_name not in active_tool_map and tool_name in self._tool_map:
                        active_tool_map[tool_name] = self._tool_map[tool_name]

                    result_text, payload, call = await self._execute_tool(tool_name, args)
                    api_id = call.get("api_id", "gridscan")
                    apis_actually_used.add(api_id)

                    if call["success"]:
                        self._context.remember_api_result(session_id, tool_name, args if isinstance(args, dict) else {}, payload)
                        # Track which API was consulted in session memory
                        memory = self._context.get_memory(session_id)
                        memory.last_api_consulted = "gridscan" if api_id == "midnight" else api_id
                        # KB-specific: remember entry_ids, chunk_ids from KB results
                        if api_id == "cardano_kb" and isinstance(payload, dict):
                            self._remember_kb_references(memory, tool_name, payload)
                        if api_id == "cardano_kb":
                            collect_evidence(evidence, payload)
                    tool_calls_made.append({"tool": tool_name, **call, "arguments": args})

                    if raw_mode:
                        raw_json_responses.append({
                            "tool": tool_name,
                            "endpoint": call["endpoint"],
                            "api_id": api_id,
                            "data": payload,
                        })

                    oai_messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_text,
                    })

                continue

            else:
                # No tool calls — final response
                reply_text = message.content or "(no response)"

                # V2: Dynamic API expansion — if the model's response indicates
                # it needs the other API, expand tools and retry (once only)
                if self._v2_mode and not expanded_once and len(selected_apis & CORE_APIS) < 2:
                    other_api = set(CORE_APIS) - selected_apis
                    acc = access.current.get()
                    if acc is not None:
                        other_api &= set(acc.apis)
                    if other_api and self._needs_other_api(reply_text, other_api):
                        expanded_once = True
                        # Add the other API's tools — full set for the expanded API
                        new_api = other_api.pop()
                        selected_apis.add(new_api)
                        selected_apis = self._with_companion_apis(selected_apis, acc)
                        active_tools, active_oai_tools = self._get_tools_for_apis(selected_apis, priority_only=False)
                        active_tool_map = {t["name"]: t for t in active_tools}
                        logger.info(f"V2: Dynamically expanding to include '{new_api}'")
                        # Add a system note and continue the loop
                        oai_messages.append({"role": "assistant", "content": reply_text})
                        expansion_note = (
                            f"You now have access to additional tools from the {new_api.replace('_', ' ').title()} API. "
                            f"Please use them to provide a more complete answer."
                        )
                        oai_messages.append({"role": "user", "content": expansion_note})
                        system_prompt = self._build_system_prompt(session_id, selected_apis)
                        system_prompt += self._partial_reference_note(session_id, actual_message) + id_note
                        continue

                # In raw mode, override the reply with the actual raw JSON
                if raw_mode and raw_json_responses:
                    json_blocks = []
                    for rj in raw_json_responses:
                        api_label = f" [{rj.get('api_id', '')}]" if self._v2_mode else ""
                        json_blocks.append(f"**{rj['endpoint']}{api_label}**\n```json\n{json.dumps(rj['data'], indent=2, default=str)}\n```")
                    reply_text = "\n\n".join(json_blocks)
                else:
                    reply_text = self._context.expand_shortened(session_id, reply_text)

                if self._v2_mode and len(apis_actually_used & CORE_APIS) > 1:
                    self._context.get_memory(session_id).last_api_consulted = "both"
                self._context.add_assistant_message(session_id, reply_text)
                return {
                    "reply": reply_text,
                    "tool_calls": tool_calls_made,
                    "session_id": session_id,
                    "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
                    "model": self.config.model,
                    "key_source": "request" if request_api_key.get() else "operator",
                    "raw_json": raw_json_responses,
                    "apis_used": sorted(apis_actually_used),
                    "evidence": evidence,
                }

        return {
            "reply": "I made several API calls but couldn't complete the analysis. Try a more specific question.",
            "tool_calls": tool_calls_made,
            "session_id": session_id,
            "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
            "model": self.config.model,
            "key_source": "request" if request_api_key.get() else "operator",
            "raw_json": raw_json_responses,
            "apis_used": sorted(apis_actually_used),
            "evidence": evidence,
        }

    def _needs_other_api(self, reply_text: str, other_apis: set[str]) -> bool:
        """Detect if the model's response indicates it needs the other API."""
        lower = reply_text.lower()
        if "cardano_kb" in other_apis or "knowledge" in other_apis:
            indicators = [
                "technical documentation", "knowledge base", "don't have access to documentation",
                "can't access technical", "protocol specification", "i would need",
                "for a technical explanation", "documentation would help",
                "i don't have information about how", "i can't explain the mechanism",
            ]
            return any(ind in lower for ind in indicators)
        if "gridscan" in other_apis:
            indicators = [
                "actual blockchain data", "i would need to look up", "can't retrieve",
                "don't have access to live", "real-time data", "need to query the blockchain",
                "i can't show you the actual", "would need to fetch",
            ]
            return any(ind in lower for ind in indicators)
        return False

    @staticmethod
    def _remember_kb_references(memory: SessionMemory, tool_name: str, payload: Any):
        """Extract and remember KB-specific references from tool results."""
        def _extract(node: Any, depth: int = 0):
            if depth > 5:
                return
            if isinstance(node, dict):
                # Entry IDs
                for key in ("entry_id", "id"):
                    val = node.get(key)
                    if isinstance(val, str) and val.startswith("e_"):
                        memory.add_kb_entry_id(val)
                # Chunk IDs
                for key in ("chunk_id",):
                    val = node.get(key)
                    if isinstance(val, str) and val.startswith("c_"):
                        memory.add_kb_chunk_id(val)
                # Source URLs
                for key in ("source_url", "canonical_url", "url"):
                    val = node.get(key)
                    if isinstance(val, str) and val.startswith("http"):
                        memory.add_kb_source_url(val)
                # Titles / concepts
                title = node.get("title")
                if isinstance(title, str) and len(title) > 3:
                    memory.add_kb_concept(title)
                # Categories
                meta = node.get("metadata")
                if isinstance(meta, dict):
                    cats = meta.get("categories")
                    if isinstance(cats, list):
                        for c in cats:
                            if isinstance(c, str):
                                memory.add_kb_concept(c)
                # Recurse
                for v in node.values():
                    _extract(v, depth + 1)
            elif isinstance(node, list):
                for item in node[:20]:  # Cap list traversal
                    _extract(item, depth + 1)

        _extract(payload)

    # --- Utility methods ---

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def tool_names(self) -> list[str]:
        return [t["name"] for t in self._tools]

    @property
    def api_call_log(self) -> list[dict]:
        if self._v2_mode:
            # Merge logs from all API clients
            combined = []
            for api_id in self._registry.api_ids:
                client = self._registry.get_client(api_id)
                if client:
                    combined.extend(client.call_log)
            combined.sort(key=lambda x: x.get("timestamp", 0))
            return combined
        return self._api.call_log

    @property
    def api_analytics(self) -> dict:
        """Get aggregated analytics across all API calls."""
        if self._v2_mode:
            combined = {
                "total_calls": 0,
                "total_errors": 0,
                "total_duration_ms": 0,
                "apis": {},
            }
            for api_id in self._registry.api_ids:
                client = self._registry.get_client(api_id)
                if client:
                    api_tools = self._registry.get_tools(api_id)
                    analytics = client.get_analytics(total_endpoints=len(api_tools))
                    combined["total_calls"] += analytics.get("total_calls", 0)
                    combined["total_errors"] += analytics.get("total_errors", 0)
                    combined["total_duration_ms"] += analytics.get("total_duration_ms", 0)
                    combined["apis"][api_id] = analytics
            combined["total_endpoints"] = len(self._tools)
            return combined
        return self._api.get_analytics(total_endpoints=len(self._tools))

    @property
    def backend_type(self) -> str:
        return "emergent/litellm" if self._use_emergent else "anthropic"

    @property
    def v2_mode(self) -> bool:
        return self._v2_mode

    @property
    def registry(self) -> APIRegistry:
        return self._registry

    def get_session_memory(self, session_id: str) -> dict:
        mem = self._context.get_memory(session_id) if self._context.has_session(session_id) else SessionMemory()
        return {
            "stake_addresses": mem.stake_addresses,
            "payment_addresses": mem.payment_addresses,
            "pool_ids": mem.pool_ids,
            "tx_hashes": mem.tx_hashes,
            "block_hashes": mem.block_hashes,
            "drep_ids": mem.drep_ids,
            "asset_units": mem.asset_units,
            "epochs": mem.epochs,
            "block_numbers": mem.block_numbers,
            "last_entity": {"type": mem.last_entity_type, "value": mem.last_entity_value},
            "last_api_consulted": mem.last_api_consulted,
            "kb_entry_ids": mem.kb_entry_ids,
            "kb_chunk_ids": mem.kb_chunk_ids,
            "kb_source_urls": mem.kb_source_urls,
            "kb_concepts": mem.kb_concepts,
        }

    def clear_session(self, session_id: str):
        self._context.clear_session(session_id)

    def list_sessions(self) -> list[str]:
        return self._context.list_sessions()

    async def close(self):
        await self._registry.close()
        await self._api.close()
