"""
Main agent orchestrator.

Ties together the AI model, tool definitions, API client,
and conversation context into a single chat() interface.

Supports two backends:
  1. Emergent universal key (EMERGENT_LLM_KEY) — via litellm proxy
  2. Raw Anthropic SDK (ANTHROPIC_API_KEY) — for standalone/exported usage
"""
import asyncio
import json
import logging
import os
from datetime import datetime, timezone
from typing import Any

import contextvars

import litellm

from gridscan_agent.config import AgentConfig
from gridscan_agent.spec_loader import load_openapi_spec, build_tool_definitions
from gridscan_agent.api_client import GridscanAPIClient
from gridscan_agent.context import ConversationContext, SessionMemory

logger = logging.getLogger("gridscan_agent")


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


class GridscanAgent:
    """
    Cardano blockchain AI agent backed by the Gridscan API.

    The model receives all API endpoints as tools, picks which to call,
    gets raw JSON back, and answers the user using real data.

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
        self._tools_openai_format: list[dict] = []  # OpenAI function-calling format (works cross-provider via litellm)
        self._tools_anthropic_format: list[dict] = []  # Native Anthropic format
        self._tool_map: dict[str, dict] = {}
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
        logger.info(f"Loading OpenAPI spec from {self.config.openapi_spec_url}")
        # The spec fetch is a blocking HTTP call: run it in a thread so other chats keep going.
        spec = await asyncio.to_thread(load_openapi_spec, self.config.openapi_spec_url)

        self._tools = build_tool_definitions(
            spec,
            excluded_operations=self.config.excluded_endpoints,
            included_tags=self.config.included_tags,
        )

        for tool in self._tools:
            self._tool_map[tool["name"]] = tool
            # OpenAI function-calling format (used by litellm)
            self._tools_openai_format.append({
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"],
                },
            })
            # Native Anthropic format
            self._tools_anthropic_format.append({
                "name": tool["name"],
                "description": tool["description"],
                "input_schema": tool["input_schema"],
            })

        self._initialized = True
        backend = "emergent/litellm" if self._use_emergent else "anthropic SDK"
        logger.info(f"Loaded {len(self._tools)} tools | LLM backend: {backend}")

    def _build_system_prompt(self, session_id: str) -> str:
        base = self.config.system_prompt
        memory = self._context.get_memory(session_id)
        ctx_summary = memory.get_context_summary()
        return f"{base}\n\n## Current Session Context\n{ctx_summary}"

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

    def _build_litellm_params(self, messages: list, system_prompt: str) -> dict:
        """Build the litellm.acompletion() params for either Emergent or raw Anthropic."""
        # Prepend system message
        full_messages = [{"role": "system", "content": system_prompt}] + messages

        params = {
            "messages": full_messages,
            "tools": self._tools_openai_format,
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

        Returns ``(result_text, payload, call)``: ``result_text`` is what the model sees (capped
        at 50,000 characters to protect its context); ``payload`` is the complete API response,
        never truncated, for /raw output; ``call`` describes this call (endpoint, status_code,
        duration_ms, success). ``call`` comes from this call's own result, not the shared call
        log: a tool name the model made up never reaches the API, so the log's last entry would
        be an earlier call."""
        tool_def = self._tool_map.get(tool_name)
        if not tool_def:
            payload = {"error": True, "message": f"Unknown tool: {tool_name}"}
            call = {"endpoint": tool_name, "status_code": 0, "duration_ms": 0, "success": False}
            return json.dumps(payload), payload, call

        # Arguments might be a JSON string
        if isinstance(arguments, str):
            try:
                arguments = json.loads(arguments)
            except json.JSONDecodeError:
                arguments = {}

        logger.info(f"Tool call: {tool_name}({json.dumps(arguments)[:200]})")
        result = await self._api.call_tool(tool_def, arguments)
        call = {
            "endpoint": result.get("endpoint", tool_name),
            "status_code": result.get("status_code", 0),
            "duration_ms": result.get("duration_ms", 0),
            "success": bool(result.get("success")),
        }

        if result["success"]:
            payload = result["data"]
        else:
            payload = {
                "error": True,
                "status_code": result["status_code"],
                "message": result["data"],
            }
        result_text = json.dumps(self._with_amounts(self._with_utc_times(payload)), indent=2, default=str)

        # Cap what the model sees; the complete payload is still returned for /raw output.
        if len(result_text) > 50000:
            result_text = result_text[:50000] + "\n... (truncated)"

        return result_text, payload, call

    async def chat(self, session_id: str, user_message: str) -> dict[str, Any]:
        """
        Process a user message and return the agent's response.

        Commands:
            /raw <query>  — returns complete unformatted JSON from API calls
            /tools        — lists all available tool names

        Returns:
            {
                "reply": str,
                "tool_calls": list,
                "session_id": str,
                "tokens_used": dict,
                "raw_json": list | None,   # populated when /raw is used
            }
        """
        if not self._initialized:
            await self.initialize()

        # --- Handle /tools command ---
        stripped = user_message.strip()
        if stripped.lower() == "/tools":
            by_tag: dict[str, list] = {}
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
                }

        self._context.add_user_message(session_id, actual_message)
        system_prompt = self._build_system_prompt(session_id)
        system_prompt += self._partial_reference_note(session_id, actual_message)
        if raw_mode:
            system_prompt += "\n\nIMPORTANT: The user wants RAW JSON output. After calling the API, return the COMPLETE unformatted JSON response in a code block. Do NOT summarize, do NOT omit any fields, do NOT add commentary. Just the raw JSON."

        tool_calls_made = []
        raw_json_responses = [] if raw_mode else None
        total_input_tokens = 0
        total_output_tokens = 0

        # Build messages in OpenAI format for litellm
        raw_messages = self._context.get_messages(session_id)
        # Convert to plain OpenAI format
        oai_messages = []
        for msg in raw_messages:
            if msg["role"] == "user":
                if isinstance(msg["content"], str):
                    oai_messages.append({"role": "user", "content": msg["content"]})
                elif isinstance(msg["content"], list):
                    # Tool results — convert to OpenAI tool message format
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
                    # Assistant message with tool calls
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

        for iteration in range(self.config.max_tool_calls_per_turn + 1):
            params = self._build_litellm_params(oai_messages, system_prompt)

            try:
                response = await litellm.acompletion(**params)
            except Exception as e:
                logger.error(f"LLM call failed: {e}")
                return {
                    "reply": f"LLM error: {str(e)}",
                    "tool_calls": tool_calls_made,
                    "session_id": session_id,
                    "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
                "model": self.config.model, "key_source": "request" if request_api_key.get() else "operator",
                    "raw_json": raw_json_responses,
                }

            # Token usage
            if hasattr(response, "usage") and response.usage:
                total_input_tokens += getattr(response.usage, "prompt_tokens", 0)
                total_output_tokens += getattr(response.usage, "completion_tokens", 0)

            choice = response.choices[0]
            message = choice.message

            # Check for tool calls
            if message.tool_calls:
                # Add assistant message with tool calls to conversation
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

                # Execute each tool call
                for tc in message.tool_calls:
                    tool_name = tc.function.name
                    try:
                        args = json.loads(tc.function.arguments) if isinstance(tc.function.arguments, str) else tc.function.arguments
                    except json.JSONDecodeError:
                        args = {}

                    result_text, payload, call = await self._execute_tool(tool_name, args)
                    if call["success"]:
                        # Keep the full identifiers: the result itself is gone after this turn.
                        self._context.remember_api_result(session_id, tool_name, args if isinstance(args, dict) else {}, payload)
                    tool_calls_made.append({"tool": tool_name, **call, "arguments": args})

                    # Capture raw JSON for /raw mode: the complete API response, not the
                    # copy capped for the model (which no longer parses once cut).
                    if raw_mode:
                        raw_json_responses.append({
                            "tool": tool_name,
                            "endpoint": call["endpoint"],
                            "data": payload,
                        })

                    # Add tool result
                    oai_messages.append({
                        "role": "tool",
                        "tool_call_id": tc.id,
                        "content": result_text,
                    })

                # Continue loop for next LLM call
                continue

            else:
                # No tool calls — final response
                reply_text = message.content or "(no response)"

                # In raw mode, override the reply with the actual raw JSON
                if raw_mode and raw_json_responses:
                    json_blocks = []
                    for rj in raw_json_responses:
                        json_blocks.append(f"**{rj['endpoint']}**\n```json\n{json.dumps(rj['data'], indent=2, default=str)}\n```")
                    reply_text = "\n\n".join(json_blocks)
                else:
                    # Users copy identifiers into their next question; write any the model
                    # shortened in full when the session knows exactly which one it is.
                    reply_text = self._context.expand_shortened(session_id, reply_text)

                self._context.add_assistant_message(session_id, reply_text)
                return {
                    "reply": reply_text,
                    "tool_calls": tool_calls_made,
                    "session_id": session_id,
                    "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
                "model": self.config.model, "key_source": "request" if request_api_key.get() else "operator",
                    "raw_json": raw_json_responses,
                }

        return {
            "reply": "I made several API calls but couldn't complete the analysis. Try a more specific question.",
            "tool_calls": tool_calls_made,
            "session_id": session_id,
            "tokens_used": {"input": total_input_tokens, "output": total_output_tokens},
            "model": self.config.model, "key_source": "request" if request_api_key.get() else "operator",
            "raw_json": raw_json_responses,
        }

    # --- Utility methods ---

    @property
    def tool_count(self) -> int:
        return len(self._tools)

    @property
    def tool_names(self) -> list[str]:
        return [t["name"] for t in self._tools]

    @property
    def api_call_log(self) -> list[dict]:
        return self._api.call_log

    @property
    def api_analytics(self) -> dict:
        """Get aggregated analytics across all API calls."""
        return self._api.get_analytics(total_endpoints=len(self._tools))

    @property
    def backend_type(self) -> str:
        return "emergent/litellm" if self._use_emergent else "anthropic"

    def get_session_memory(self, session_id: str) -> dict:
        # Looking at a session that doesn't exist mustn't create it (that would let anyone fill
        # memory with sessions just by asking about them).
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
        }

    def clear_session(self, session_id: str):
        self._context.clear_session(session_id)

    def list_sessions(self) -> list[str]:
        return self._context.list_sessions()

    async def close(self):
        await self._api.close()
