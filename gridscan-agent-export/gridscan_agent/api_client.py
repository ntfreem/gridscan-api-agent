"""
HTTP client for making API calls using tool metadata.

Handles authentication, rate limiting, URL building from tool definitions,
and returns raw JSON responses.

V2: supports configurable auth headers for different APIs (Gridscan, Cardano KB, etc.),
circuit breaker for failure resilience.
"""
import time
import json
import asyncio
import logging
import re
from collections import deque
from typing import Any, Optional
from urllib.parse import quote

import httpx

from gridscan_agent import access

logger = logging.getLogger("gridscan_agent.api_client")


class RateLimiter:
    """Simple token-bucket rate limiter."""

    def __init__(self, max_per_minute: int = 50):
        self.max_per_minute = max_per_minute
        self.tokens = max_per_minute
        self.last_refill = time.monotonic()
        self._lock = asyncio.Lock()

    async def acquire(self):
        async with self._lock:
            now = time.monotonic()
            elapsed = now - self.last_refill
            self.tokens = min(self.max_per_minute, self.tokens + elapsed * (self.max_per_minute / 60))
            self.last_refill = now
            if self.tokens < 1:
                wait = (1 - self.tokens) / (self.max_per_minute / 60)
                logger.info(f"Rate limited — waiting {wait:.1f}s")
                await asyncio.sleep(wait)
                self.tokens = 1
            self.tokens -= 1


class CircuitBreaker:
    """Prevents repeated calls to an API that is consistently failing.

    States:
        CLOSED   — normal operation, calls go through
        OPEN     — fast-fail without HTTP calls (after `threshold` consecutive failures)
        HALF_OPEN — after `cooldown_seconds`, allow one probe call; success → CLOSED, failure → OPEN

    Thread-safe via asyncio.Lock.
    """

    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"

    def __init__(self, threshold: int = 5, cooldown_seconds: float = 30.0):
        self.threshold = threshold
        self.cooldown_seconds = cooldown_seconds
        self._state = self.CLOSED
        self._consecutive_failures = 0
        self._opened_at: float = 0.0
        self._probe_started: float | None = None  # when the half-open probe went out
        self._lock = asyncio.Lock()

    @property
    def state(self) -> str:
        return self._state

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    async def allow_request(self) -> bool:
        """Check whether a request should be allowed through."""
        async with self._lock:
            if self._state == self.CLOSED:
                return True
            if self._state == self.OPEN:
                elapsed = time.monotonic() - self._opened_at
                if elapsed >= self.cooldown_seconds:
                    self._state = self.HALF_OPEN
                    self._probe_started = time.monotonic()
                    logger.info(f"Circuit breaker → HALF_OPEN (cooldown {self.cooldown_seconds}s elapsed)")
                    return True
                return False
            # HALF_OPEN: one probe at a time. If a probe never reported back (its task was
            # cancelled), let another through after a cooldown rather than staying stuck.
            now = time.monotonic()
            if self._probe_started is not None and now - self._probe_started < self.cooldown_seconds:
                return False
            self._probe_started = now
            return True

    async def record_success(self):
        """Record a successful call — resets the breaker."""
        async with self._lock:
            if self._consecutive_failures > 0 or self._state != self.CLOSED:
                logger.info(f"Circuit breaker → CLOSED (success after {self._consecutive_failures} failures)")
            self._consecutive_failures = 0
            self._state = self.CLOSED
            self._probe_started = None

    async def record_failure(self):
        """Record a failed call — may trip the breaker."""
        async with self._lock:
            self._consecutive_failures += 1
            if self._state == self.HALF_OPEN:
                # Probe failed — reopen
                self._state = self.OPEN
                self._opened_at = time.monotonic()
                self._probe_started = None
                logger.warning(f"Circuit breaker → OPEN (probe failed, waiting {self.cooldown_seconds}s)")
            elif self._consecutive_failures >= self.threshold:
                self._state = self.OPEN
                self._opened_at = time.monotonic()
                logger.warning(
                    f"Circuit breaker → OPEN ({self._consecutive_failures} consecutive failures, "
                    f"waiting {self.cooldown_seconds}s)"
                )

    def get_status(self) -> dict:
        return {
            "state": self._state,
            "consecutive_failures": self._consecutive_failures,
            "threshold": self.threshold,
            "cooldown_seconds": self.cooldown_seconds,
        }


class GridscanAPIClient:
    """
    Makes HTTP calls to an API using tool metadata.

    V2: auth_header_name and auth_header_value_prefix allow configuring authentication
    for different APIs. Defaults to Gridscan's x-project-id header for backward compatibility.

    Usage:
        # Gridscan (backward compatible)
        client = GridscanAPIClient(base_url="https://ada.api.gridscan.io", api_key="...")

        # Cardano KB
        client = GridscanAPIClient(
            base_url="https://kb-api.example.com",
            api_key="ckb_key_secret",
            auth_header_name="X-API-Key",
        )
    """

    def __init__(
        self,
        base_url: str = "https://ada.api.gridscan.io",
        api_key: str = "",
        timeout: int = 30,
        max_per_minute: int = 50,
        max_log_entries: int = 10_000,
        auth_header_name: str = "x-project-id",
        auth_header_value_prefix: str = "",
        api_id: str = "gridscan",
        circuit_breaker_threshold: int = 5,
        circuit_breaker_cooldown: float = 30.0,
        extra_headers: Optional[dict] = None,
    ):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout = timeout
        self.auth_header_name = auth_header_name
        self.auth_header_value_prefix = auth_header_value_prefix
        self.api_id = api_id
        self.extra_headers = dict(extra_headers or {})
        self.rate_limiter = RateLimiter(max_per_minute)
        self.circuit_breaker = CircuitBreaker(circuit_breaker_threshold, circuit_breaker_cooldown)
        self._client = httpx.AsyncClient(timeout=timeout)
        # The log keeps the most recent calls only; analytics are counted as calls happen, so they
        # still cover every call since start-up.
        self._call_log: deque[dict] = deque(maxlen=max_log_entries or None)
        self._stats: dict[str, dict] = {}
        self._total_calls = 0
        self._total_errors = 0
        self._total_ms = 0

    async def call_tool(self, tool_def: dict, arguments: dict[str, Any]) -> dict:
        """
        Execute an API call based on a tool definition and the model's arguments.

        Returns:
            {
                "success": bool,
                "status_code": int,
                "data": <parsed JSON or error string>,
                "endpoint": str,
                "duration_ms": int,
            }
        """
        path_template = tool_def["_path"]
        method = tool_def["_method"]
        params_map = tool_def["_params_map"]

        # Build URL: substitute path params, collect query params
        path = path_template
        query_params = {}
        body_data = {}

        for arg_name, arg_value in arguments.items():
            meta = params_map.get(arg_name)
            if not meta:
                # Unknown param — try as query
                query_params[arg_name] = arg_value
                continue

            if meta["in"] == "path":
                text = str(arg_value)
                if text in ("", ".", ".."):
                    # HTTP clients resolve "." and ".." segments even when encoded, so these would
                    # call a different endpoint.
                    return self._rejected(tool_def, f"Invalid value for path parameter '{arg_name}': {text!r}")
                # Encode the value as a single path segment: a "/", "?" or "#" in it must not change
                # which endpoint is called ("../signup" used to reach /api/signup).
                path = path.replace(f"{{{arg_name}}}", quote(text, safe=""))
            elif meta["in"] == "query":
                query_params[arg_name] = arg_value
            elif meta["in"] == "body":
                body_data[arg_name] = arg_value

        missing = re.findall(r"\{([^{}]+)\}", path)
        if missing:
            return self._rejected(tool_def, "Missing required path parameter(s): " + ", ".join(missing))

        # Per-caller limits (see access.py): which APIs, and for the Knowledge Base the caller's
        # workspace, knowledge classes and Knowledge Base key. Nothing the model sends can widen them.
        acc = access.current.get()
        api_of_tool = tool_def.get("_api_id") or self.api_id
        is_kb = api_of_tool == "cardano_kb"
        if acc is not None and api_of_tool not in acc.apis:
            return self._rejected(tool_def, f"The {api_of_tool} API is not available for this request.")
        if is_kb and (acc is not None or access.enforced()):
            reason = ("No caller context for a Knowledge Base request." if acc is None else
                      access.limit_kb_request(acc, path_template, method, query_params, body_data))
            if reason:
                return self._rejected(tool_def, reason)

        # Circuit breaker: fast-fail if the API is in a failure state
        if not await self.circuit_breaker.allow_request():
            cb = self.circuit_breaker.get_status()
            msg = (
                f"API '{self.api_id}' circuit breaker is OPEN "
                f"({cb['consecutive_failures']} consecutive failures). "
                f"Will retry after cooldown ({cb['cooldown_seconds']}s)."
            )
            logger.warning(msg)
            result = {
                "success": False,
                "status_code": 0,
                "data": msg,
                "endpoint": f"{method} {path}",
                "url": f"{self.base_url}{path}",
                "duration_ms": 0,
                "circuit_breaker": "open",
            }
            entry = {
                "tool": tool_def["name"],
                "endpoint": result["endpoint"],
                "api_id": tool_def.get("_api_id", self.api_id),
                "status": 0,
                "duration_ms": 0,
                "success": False,
                "timestamp": time.time(),
                "circuit_breaker": "open",
            }
            self._call_log.append(entry)
            self._count(entry)
            return result

        await self.rate_limiter.acquire()

        url = f"{self.base_url}{path}"
        headers = {"Accept": "application/json", **self.extra_headers}
        api_key = acc.kb_key if (is_kb and acc is not None) else self.api_key
        if api_key and self.auth_header_name:
            value = f"{self.auth_header_value_prefix}{api_key}" if self.auth_header_value_prefix else api_key
            headers[self.auth_header_name] = value

        start = time.monotonic()
        try:
            if method == "GET":
                resp = await self._client.get(url, params=query_params, headers=headers)
            elif method == "POST":
                resp = await self._client.post(url, params=query_params, headers=headers, json=body_data)
            else:
                resp = await self._client.request(method, url, params=query_params, headers=headers, json=body_data or None)

            duration_ms = int((time.monotonic() - start) * 1000)

            # Parse response
            try:
                data = resp.json()
            except Exception:
                data = resp.text

            if is_kb and acc is not None and 200 <= resp.status_code < 300:
                data = access.filter_kb_payload(data, acc)

            result = {
                "success": 200 <= resp.status_code < 300,
                "status_code": resp.status_code,
                "data": data,
                "endpoint": f"{method} {path}",
                "url": str(resp.url),
                "duration_ms": duration_ms,
            }

            # Rate limit headers
            # Only a plain integer: anything else used to raise here and turn a good response
            # into "Request failed".
            rl_remaining = (resp.headers.get("X-RateLimit-Remaining") or "").strip()
            if rl_remaining.isdigit():
                result["rate_limit_remaining"] = int(rl_remaining)

        except httpx.TimeoutException:
            duration_ms = int((time.monotonic() - start) * 1000)
            result = {
                "success": False,
                "status_code": 0,
                "data": f"Request timed out after {self.timeout}s",
                "endpoint": f"{method} {path}",
                "url": url,
                "duration_ms": duration_ms,
            }
        except Exception as e:
            duration_ms = int((time.monotonic() - start) * 1000)
            result = {
                "success": False,
                "status_code": 0,
                "data": f"Request failed: {str(e)}",
                "endpoint": f"{method} {path}",
                "url": url,
                "duration_ms": duration_ms,
            }

        # Log the call
        entry = {
            "tool": tool_def["name"],
            "endpoint": result["endpoint"],
            "api_id": tool_def.get("_api_id", self.api_id),
            "status": result["status_code"],
            "duration_ms": duration_ms,
            "success": result["success"],
            "timestamp": time.time(),
            "caller": acc.caller_id if acc is not None else None,
        }
        self._call_log.append(entry)
        self._count(entry)
        logger.info(f"API call: {result['endpoint']} → {result['status_code']} ({duration_ms}ms)")

        # Update circuit breaker. Only the API failing counts: no answer (timeout, connection
        # error), a 5xx, or 429. A 4xx such as 404 is the API answering a bad request (a mistyped
        # hash): counting it would let a few bad lookups block every session.
        if self.is_api_failure(result["status_code"]):
            await self.circuit_breaker.record_failure()
        else:
            await self.circuit_breaker.record_success()

        return result

    @staticmethod
    def is_api_failure(status_code: int) -> bool:
        """Whether a response means the API itself is failing (for the circuit breaker)."""
        return status_code == 0 or status_code >= 500 or status_code == 429

    @staticmethod
    def _rejected(tool_def: dict, message: str) -> dict:
        """A call refused before it was sent: not made, so not logged or counted."""
        endpoint = f"{tool_def['_method']} {tool_def['_path']}"
        logger.info(f"API call refused: {endpoint}: {message}")
        return {"success": False, "status_code": 0, "data": message, "endpoint": endpoint,
                "url": "", "duration_ms": 0}

    def _count(self, c: dict):
        """Add one call to the running analytics totals."""
        self._total_calls += 1
        self._total_ms += c["duration_ms"]
        if not c["success"]:
            self._total_errors += 1
        s = self._stats.setdefault(c["tool"], {
            "calls": 0, "errors": 0, "total_ms": 0,
            "min_ms": float("inf"), "max_ms": 0,
            "last_status": 0, "endpoint_path": c.get("endpoint", ""),
        })
        s["calls"] += 1
        s["total_ms"] += c["duration_ms"]
        s["min_ms"] = min(s["min_ms"], c["duration_ms"])
        s["max_ms"] = max(s["max_ms"], c["duration_ms"])
        s["last_status"] = c["status"]
        if not c["success"]:
            s["errors"] += 1

    @property
    def call_log(self) -> list[dict]:
        """The most recent calls (up to max_log_entries), oldest first, for auditing."""
        return list(self._call_log)

    def get_analytics(self, total_endpoints: int = 0) -> dict:
        """Analytics for every call since start-up: usage by endpoint, error rates, latency stats.
        ``total_endpoints`` is how many endpoints are available as tools, for coverage."""
        total = self._total_calls
        errors = self._total_errors
        total_duration = self._total_ms
        ep_stats = self._stats

        # Compute averages and sort by call count
        endpoints = {}
        for ep, s in sorted(ep_stats.items(), key=lambda x: x[1]["calls"], reverse=True):
            endpoints[ep] = {
                "calls": s["calls"],
                "errors": s["errors"],
                "error_rate": round(s["errors"] / s["calls"] * 100, 1) if s["calls"] else 0,
                "avg_ms": round(s["total_ms"] / s["calls"]) if s["calls"] else 0,
                "min_ms": s["min_ms"] if s["min_ms"] != float("inf") else 0,
                "max_ms": s["max_ms"],
                "endpoint_path": s["endpoint_path"],
            }

        return {
            "total_calls": total,
            "total_errors": errors,
            "error_rate": round(errors / total * 100, 1) if total else 0,
            "avg_duration_ms": round(total_duration / total) if total else 0,
            "unique_endpoints_used": len(ep_stats),
            "total_endpoints_available": total_endpoints,
            "coverage_pct": round(len(ep_stats) / total_endpoints * 100, 1) if total_endpoints else 0,
            "endpoints": endpoints,
        }

    async def close(self):
        await self._client.aclose()
