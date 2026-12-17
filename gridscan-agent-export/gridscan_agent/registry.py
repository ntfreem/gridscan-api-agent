"""
Multi-API registry for V2.

Manages multiple API integrations (Gridscan, Cardano KB, etc.),
each with its own spec, tools, client, and configuration.
"""
import asyncio
import logging
import os
from typing import Optional

from gridscan_agent.config import (
    APIRegistration,
    AgentConfig,
    default_gridscan_registration,
    default_cardano_kb_registration,
    default_midnight_registration,
    KB_INTERNAL_OPERATIONS,
    KB_EXCLUDED_OPERATIONS,
)
from gridscan_agent.spec_loader import (
    load_openapi_spec,
    load_openapi_spec_file,
    build_tool_definitions,
    resolve_refs,
)
from gridscan_agent.api_client import GridscanAPIClient

logger = logging.getLogger("gridscan_agent.registry")


class APIEntry:
    """Runtime state for one registered API."""

    __slots__ = ("registration", "spec", "tools", "tool_map", "client", "healthy")

    def __init__(self, reg: APIRegistration):
        self.registration = reg
        self.spec: Optional[dict] = None
        self.tools: list[dict] = []
        self.tool_map: dict[str, dict] = {}  # tool_name -> tool_def
        self.client: Optional[GridscanAPIClient] = None
        self.healthy: Optional[bool] = None  # None = unknown


class APIRegistry:
    """
    Manages multiple API registrations with independent specs, tools, and clients.

    Usage:
        registry = APIRegistry(config)
        await registry.initialize()

        # Get all tools for a specific API
        kb_tools = registry.get_tools("cardano_kb")

        # Get the right client for a tool call
        client, tool_def = registry.resolve_tool("cardano_kb_searchHybrid")

        # Health check
        status = await registry.health_check("cardano_kb")
    """

    def __init__(self, config: AgentConfig):
        self._config = config
        self._apis: dict[str, APIEntry] = {}
        self._global_tool_map: dict[str, tuple[str, dict]] = {}  # tool_name -> (api_id, tool_def)
        self._init_lock = asyncio.Lock()
        self._initialized = False

    @property
    def api_ids(self) -> list[str]:
        return list(self._apis.keys())

    @property
    def all_tools(self) -> list[dict]:
        """Combined tool list across all enabled APIs."""
        result = []
        for entry in self._apis.values():
            if entry.registration.enabled:
                result.extend(entry.tools)
        return result

    def get_api(self, api_id: str) -> Optional[APIEntry]:
        return self._apis.get(api_id)

    def get_tools(self, api_id: str) -> list[dict]:
        """Get tools for a specific API."""
        entry = self._apis.get(api_id)
        if entry and entry.registration.enabled:
            return entry.tools
        return []

    def get_client(self, api_id: str) -> Optional[GridscanAPIClient]:
        """Get the client for a specific API."""
        entry = self._apis.get(api_id)
        return entry.client if entry else None

    def resolve_tool(self, tool_name: str) -> Optional[tuple[GridscanAPIClient, dict]]:
        """Look up a tool name → (client, tool_def)."""
        entry = self._global_tool_map.get(tool_name)
        if entry is None:
            return None
        api_id, tool_def = entry
        client = self.get_client(api_id)
        if client is None:
            return None
        return (client, tool_def)

    def tool_api_id(self, tool_name: str) -> Optional[str]:
        """Return the api_id a tool belongs to."""
        entry = self._global_tool_map.get(tool_name)
        return entry[0] if entry else None

    async def initialize(self) -> dict:
        """
        Load specs and build tools for all registered APIs.
        Returns a summary dict: {api_id: {"tools": N, "status": "ok"|"error", ...}}
        """
        async with self._init_lock:
            if self._initialized:
                return self._summary()

            registrations = self._config.api_registrations
            if not registrations:
                registrations = self._build_legacy_registrations()

            for reg in registrations:
                if not reg.enabled:
                    logger.info(f"API '{reg.api_id}' disabled — skipping")
                    continue
                entry = APIEntry(reg)
                try:
                    await self._init_api(entry)
                    self._apis[reg.api_id] = entry
                    logger.info(f"API '{reg.api_id}' initialized: {len(entry.tools)} tools")
                except Exception as e:
                    logger.error(f"Failed to initialize API '{reg.api_id}': {e}")
                    entry.healthy = False
                    self._apis[reg.api_id] = entry

            # Build global tool map (detect collisions)
            self._global_tool_map.clear()
            for api_id, entry in self._apis.items():
                for tool in entry.tools:
                    name = tool["name"]
                    if name in self._global_tool_map:
                        existing_api = self._global_tool_map[name][0]
                        logger.warning(
                            f"Tool name collision: '{name}' exists in both "
                            f"'{existing_api}' and '{api_id}' — keeping '{existing_api}'"
                        )
                    else:
                        self._global_tool_map[name] = (api_id, tool)

            self._initialized = True
            return self._summary()

    def _build_legacy_registrations(self) -> list[APIRegistration]:
        """Build API registrations from V1 config fields (backward compatibility)."""
        cfg = self._config
        gridscan = default_gridscan_registration()
        gridscan.api_key = cfg.gridscan_api_key
        gridscan.base_url = cfg.gridscan_base_url
        gridscan.openapi_url = cfg.openapi_spec_url
        gridscan.max_requests_per_minute = cfg.max_requests_per_minute
        gridscan.request_timeout = cfg.request_timeout
        gridscan.excluded_operations = cfg.excluded_endpoints
        gridscan.included_tags = cfg.included_tags

        # Only include Cardano KB if explicitly configured
        kb_key = os.environ.get("CARDANO_KB_API_KEY", "")
        kb_base = os.environ.get("CARDANO_KB_BASE_URL", "")
        kb_enabled = os.environ.get("CARDANO_KB_API_ENABLED", "false").lower() in ("true", "1", "yes")

        result = [gridscan]

        if (kb_enabled or kb_key) and not kb_base:
            logger.warning("Cardano KB is enabled but CARDANO_KB_BASE_URL is not set: KB not loaded")
        elif kb_enabled or kb_key:
            kb = default_cardano_kb_registration()
            kb.api_key = kb_key
            kb.base_url = kb_base
            # Check for local spec file
            kb_spec_file = os.environ.get("CARDANO_KB_OPENAPI_FILE", "./specs/cardano-kb-openapi.json")
            if os.path.exists(kb_spec_file):
                kb.openapi_file = kb_spec_file
            kb_spec_url = os.environ.get("CARDANO_KB_OPENAPI_URL", "")
            if kb_spec_url:
                kb.openapi_url = kb_spec_url
            kb.enabled = True
            result.append(kb)

        # The Midnight redemption schedule needs no key, so it is on unless switched off.
        if os.environ.get("MIDNIGHT_API_ENABLED", "true").lower() not in ("false", "0", "no"):
            midnight = default_midnight_registration()
            midnight.base_url = os.environ.get("MIDNIGHT_BASE_URL", "") or midnight.base_url
            result.append(midnight)

        return result

    async def _init_api(self, entry: APIEntry):
        """Load spec, build tools, create client for one API."""
        reg = entry.registration

        # Load OpenAPI spec (prefer remote for live connectivity, fall back to local)
        spec = None
        if reg.openapi_url:
            try:
                spec = await asyncio.to_thread(load_openapi_spec, reg.openapi_url)
                logger.info(f"[{reg.api_id}] Loaded remote OpenAPI spec from {reg.openapi_url}")
            except Exception as e:
                logger.warning(f"[{reg.api_id}] Remote spec failed ({e}), trying local file...")

        if spec is None and reg.openapi_file:
            # Resolve relative to working dir or the package dir
            path = reg.openapi_file
            if not os.path.isabs(path):
                # Try relative to the gridscan_agent package directory
                pkg_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
                candidates = [
                    path,
                    os.path.join(pkg_dir, path),
                    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", path),
                ]
                for candidate in candidates:
                    if os.path.exists(candidate):
                        path = candidate
                        break
            spec = await asyncio.to_thread(load_openapi_spec_file, path)
            logger.info(f"[{reg.api_id}] Loaded local OpenAPI spec from {path}")

        if spec is None:
            raise ValueError(f"No OpenAPI spec available for '{reg.api_id}'")

        entry.spec = spec

        # Resolve $ref pointers (needed for OAS 3.1 specs like Cardano KB)
        resolved = resolve_refs(spec)

        # Build tools with namespace prefix
        tools = build_tool_definitions(
            resolved,
            excluded_operations=reg.excluded_operations,
            approved_operations=reg.approved_operations,
            included_tags=reg.included_tags,
            namespace=reg.api_id,
            api_id=reg.api_id,
            resolve_references=False,  # already resolved above
        )

        entry.tools = tools
        entry.tool_map = {t["name"]: t for t in tools}

        # Create API client
        entry.client = GridscanAPIClient(
            base_url=reg.base_url,
            api_key=reg.api_key,
            timeout=reg.request_timeout,
            max_per_minute=reg.max_requests_per_minute,
            auth_header_name=reg.auth_header_name,
            auth_header_value_prefix=reg.auth_header_value_prefix,
            api_id=reg.api_id,
            extra_headers=reg.extra_headers,
        )

        entry.healthy = True

    async def health_check(self, api_id: str) -> dict:
        """Check connectivity for a specific API. Returns {"status": ..., "detail": ...}."""
        entry = self._apis.get(api_id)
        if entry is None:
            return {"status": "not_registered", "detail": f"API '{api_id}' not in registry"}
        if not entry.registration.enabled:
            return {"status": "disabled", "detail": f"API '{api_id}' is disabled"}
        if entry.client is None:
            return {"status": "no_client", "detail": f"API '{api_id}' has no client"}
        if not entry.registration.base_url:
            return {"status": "not_configured", "detail": f"API '{api_id}' has no base_url configured"}

        try:
            # Try a lightweight health endpoint
            if api_id == "cardano_kb":
                resp = await entry.client._client.get(
                    f"{entry.registration.base_url}/v1/health",
                    timeout=5,
                )
            elif not (entry.registration.openapi_url or api_id == "gridscan"):
                # No health endpoint and no remote spec (Midnight): any answer below 500 means it is up.
                resp = await entry.client._client.get(
                    entry.registration.base_url, headers=entry.registration.extra_headers, timeout=5)
            else:
                # Gridscan doesn't have a standard health endpoint; try the spec URL
                resp = await entry.client._client.get(
                    entry.registration.openapi_url or f"{entry.registration.base_url}/api/openapi.json",
                    timeout=5,
                )
            entry.healthy = resp.status_code < 500
            return {
                "status": "ok" if entry.healthy else "unhealthy",
                "status_code": resp.status_code,
            }
        except Exception as e:
            entry.healthy = False
            return {"status": "unreachable", "detail": str(e)}

    def _summary(self) -> dict:
        """Summarize initialization status."""
        result = {}
        for api_id, entry in self._apis.items():
            reg = entry.registration
            result[api_id] = {
                "name": reg.name,
                "enabled": reg.enabled,
                "tools_loaded": len(entry.tools),
                "has_client": entry.client is not None,
                "has_base_url": bool(reg.base_url),
                "healthy": entry.healthy,
                "spec_source": "remote" if entry.spec and reg.openapi_url else "local" if entry.spec else "none",
            }
        return result

    async def close(self):
        """Close all API clients."""
        for entry in self._apis.values():
            if entry.client:
                await entry.client.close()
