"""
OpenAPI spec loader and Anthropic tool definition builder.

Fetches or loads OpenAPI specs and converts endpoints into
Anthropic-compatible tool definitions so the model can call them.

V2: supports local files, OpenAPI 3.1 $ref resolution, namespaced
tool names for multi-API, and anyOf/nullable handling.
"""
import json
import os
import re
import logging
import httpx
from typing import Any

logger = logging.getLogger("gridscan_agent.spec_loader")


def load_openapi_spec(url: str, timeout: int = 30) -> dict:
    """Fetch and return the OpenAPI JSON spec from a remote URL."""
    resp = httpx.get(url, timeout=timeout)
    resp.raise_for_status()
    return resp.json()


def load_openapi_spec_file(path: str) -> dict:
    """Load an OpenAPI spec from a local JSON file."""
    resolved = os.path.abspath(path)
    logger.info(f"Loading local OpenAPI spec: {resolved}")
    with open(resolved) as f:
        return json.load(f)


def resolve_refs(spec: dict) -> dict:
    """Resolve all $ref pointers in an OpenAPI 3.1 spec by inlining the referenced schemas.

    Handles component schemas only (#/components/schemas/Name). Circular references are
    replaced with an empty object to prevent infinite recursion."""
    schemas = spec.get("components", {}).get("schemas", {})
    _resolving = set()

    def _resolve(node: Any) -> Any:
        if isinstance(node, list):
            return [_resolve(v) for v in node]
        if not isinstance(node, dict):
            return node
        if "$ref" in node:
            ref = node["$ref"]
            # Only resolve local component schema refs
            if ref.startswith("#/components/schemas/"):
                name = ref.rsplit("/", 1)[-1]
                if name in _resolving:
                    return {"type": "object", "description": f"(circular ref: {name})"}
                schema = schemas.get(name)
                if schema is None:
                    return {"type": "object", "description": f"(unresolved: {name})"}
                _resolving.add(name)
                result = _resolve(schema)
                _resolving.discard(name)
                return result
            return node
        return {k: _resolve(v) for k, v in node.items()}

    return _resolve(spec)


def _schema_to_property(schema: dict, name: str = "") -> dict:
    """Convert an OpenAPI schema to a JSON Schema property for tool definitions.

    Handles OAS 3.1 patterns: anyOf (nullable unions), $ref (already resolved),
    enums, arrays, nested objects."""

    # Handle anyOf (common OAS 3.1 pattern for nullable fields)
    if "anyOf" in schema:
        non_null = [s for s in schema["anyOf"] if s.get("type") != "null"]
        if len(non_null) == 1:
            # Nullable field: use the non-null schema
            prop = _schema_to_property(non_null[0], name)
            prop.setdefault("description", schema.get("description", ""))
            return prop
        elif non_null:
            # Union type — take the first non-null variant
            prop = _schema_to_property(non_null[0], name)
            prop.setdefault("description", schema.get("description", ""))
            return prop
        return {"type": "string", "description": schema.get("description", f"Field: {name}")}

    prop: dict[str, Any] = {}
    ptype = schema.get("type", "string")

    if ptype == "array":
        items = schema.get("items", {})
        prop["type"] = "array"
        if items:
            prop["items"] = _schema_to_property(items)
    elif ptype == "object":
        prop["type"] = "object"
        if "properties" in schema:
            props = {}
            for pname, pschema in schema["properties"].items():
                props[pname] = _schema_to_property(pschema, pname)
            prop["properties"] = props
            if "required" in schema:
                prop["required"] = schema["required"]
        if schema.get("additionalProperties"):
            prop["additionalProperties"] = True
    else:
        prop["type"] = ptype

    # Description, enum, constraints
    desc_parts = []
    if schema.get("description"):
        desc_parts.append(schema["description"])
    if schema.get("title") and not schema.get("description"):
        desc_parts.append(schema["title"])
    if schema.get("enum"):
        prop["enum"] = schema["enum"]
        desc_parts.append(f"Allowed values: {schema['enum']}")
    if schema.get("default") is not None:
        desc_parts.append(f"Default: {schema['default']}")
    if schema.get("minimum") is not None:
        desc_parts.append(f"Min: {schema['minimum']}")
    if schema.get("maximum") is not None:
        desc_parts.append(f"Max: {schema['maximum']}")
    if schema.get("maxLength") is not None:
        desc_parts.append(f"Max length: {schema['maxLength']}")
    if schema.get("maxItems") is not None:
        desc_parts.append(f"Max items: {schema['maxItems']}")
    if schema.get("example") is not None:
        desc_parts.append(f"Example: {schema['example']}")
    if schema.get("format"):
        desc_parts.append(f"Format: {schema['format']}")

    if desc_parts:
        prop["description"] = " | ".join(desc_parts)

    return prop


def _param_to_property(param: dict) -> dict:
    """Convert an OpenAPI parameter to a JSON Schema property."""
    schema = param.get("schema", {})
    prop: dict[str, Any] = {}

    # Type mapping
    ptype = schema.get("type", "string")
    prop["type"] = ptype

    # Description from param or schema
    desc_parts = []
    if param.get("description"):
        desc_parts.append(param["description"])
    if schema.get("enum"):
        desc_parts.append(f"Allowed values: {schema['enum']}")
    if schema.get("default") is not None:
        desc_parts.append(f"Default: {schema['default']}")
    if schema.get("minimum") is not None:
        desc_parts.append(f"Min: {schema['minimum']}")
    if schema.get("maximum") is not None:
        desc_parts.append(f"Max: {schema['maximum']}")
    if param.get("example") is not None:
        desc_parts.append(f"Example: {param['example']}")
    elif schema.get("example") is not None:
        desc_parts.append(f"Example: {schema['example']}")

    if desc_parts:
        prop["description"] = " | ".join(desc_parts)

    # Enum
    if schema.get("enum"):
        prop["enum"] = schema["enum"]

    return prop


def _make_tool_name(operation_id: str, method: str, path: str, namespace: str = "") -> str:
    """Create a clean tool name from the operation or path, optionally with a namespace prefix."""
    if operation_id:
        # Clean up operation IDs like "account_summary_api_accounts__stake_address__get"
        name = operation_id
        # Remove trailing _get/_post etc
        name = re.sub(r'_(?:get|post|put|patch|delete)$', '', name)
        # Remove 'api_' prefix
        name = re.sub(r'^api_', '', name)
        # Collapse double underscores
        name = re.sub(r'__+', '_', name)
    else:
        # Fallback: build from path
        name = path.replace('/api/', '').replace('/v1/', '').replace('/', '_').replace('{', '').replace('}', '')
        name = f"{method}_{name}"

    if namespace:
        name = f"{namespace}_{name}"

    # Truncate to 64 chars (Anthropic limit)
    return name[:64]


def build_tool_definitions(
    spec: dict,
    excluded_operations: list[str] | None = None,
    approved_operations: list[str] | None = None,
    included_tags: list[str] | None = None,
    namespace: str = "",
    api_id: str = "",
    resolve_references: bool = False,
) -> list[dict]:
    """
    Convert endpoints in the OpenAPI spec into Anthropic tool definitions.

    Returns a list of dicts with tool metadata. Each dict includes:
    - name, description, input_schema: for the LLM
    - _path, _method, _params_map, _operation_id, _tags, _api_id: internal metadata

    Args:
        spec: OpenAPI spec dict
        excluded_operations: operation IDs to skip
        approved_operations: if set, only these operation IDs are included
        included_tags: if set, only ops with matching tags are included
        namespace: prefix for tool names (e.g. "gridscan" or "cardano_kb")
        api_id: identifier for the API this tool belongs to
        resolve_references: if True, resolve $ref pointers before processing
    """
    if resolve_references:
        spec = resolve_refs(spec)

    excluded = set(excluded_operations or [])
    approved = set(approved_operations) if approved_operations else None
    tools = []

    for path, path_item in spec.get("paths", {}).items():
        for method, operation in path_item.items():
            if method not in ("get", "post", "put", "patch", "delete"):
                continue

            op_id = operation.get("operationId", "")
            tags = operation.get("tags", [])

            # Filter by approved list (if set, only approved ops pass)
            if approved is not None and op_id not in approved:
                continue

            # Filter by exclusion list
            tool_name = _make_tool_name(op_id, method, path, namespace)
            raw_name = _make_tool_name(op_id, method, path)  # without namespace for exclusion check
            if raw_name in excluded or op_id in excluded or tool_name in excluded:
                continue

            # Filter by included tags
            if included_tags is not None:
                if not any(t in included_tags for t in tags):
                    continue

            # Build description
            summary = operation.get("summary", "")
            desc = operation.get("description", "")
            tag_str = f"[{tags[0]}] " if tags else ""
            full_desc = f"{tag_str}{summary}"
            if desc and desc != summary:
                full_desc += f" — {desc[:200]}"

            # Build input schema from parameters
            properties = {}
            required = []
            params_map = {}  # name -> { in: "path"|"query"|"body", ... }

            for param in operation.get("parameters", []):
                pname = param["name"]
                ploc = param.get("in", "query")
                properties[pname] = _param_to_property(param)
                params_map[pname] = {"in": ploc, "schema": param.get("schema", {})}
                if param.get("required", False):
                    required.append(pname)

            # Request body (for POST endpoints)
            req_body = operation.get("requestBody", {})
            if req_body:
                content = req_body.get("content", {})
                json_schema = content.get("application/json", {}).get("schema", {})
                if json_schema:
                    # For OAS 3.1 with $ref, the schema may be a resolved object
                    body_props = json_schema.get("properties", {})
                    body_required = json_schema.get("required", [])
                    for prop_name, prop_schema in body_props.items():
                        properties[prop_name] = _schema_to_property(prop_schema, prop_name)
                        params_map[prop_name] = {"in": "body", "schema": prop_schema}
                    for req_name in body_required:
                        if req_name not in required:
                            required.append(req_name)

            tool = {
                "name": tool_name,
                "description": full_desc[:1024],  # Anthropic limit
                "input_schema": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
                # Internal metadata (not sent to Anthropic, used by api_client)
                "_path": path,
                "_method": method.upper(),
                "_params_map": params_map,
                "_operation_id": op_id,
                "_tags": tags,
                "_api_id": api_id,
                "_namespace": namespace,
            }
            tools.append(tool)

    return tools


def get_tools_summary(tools: list[dict]) -> str:
    """Return a human-readable summary of all tools for debugging."""
    lines = [f"Total tools: {len(tools)}\n"]
    # Group by tag
    by_tag: dict[str, list] = {}
    for t in tools:
        tag = t.get("_tags", ["Other"])[0] if t.get("_tags") else "Other"
        by_tag.setdefault(tag, []).append(t)
    for tag in sorted(by_tag):
        lines.append(f"\n{tag} ({len(by_tag[tag])} endpoints):")
        for t in by_tag[tag]:
            req = t["input_schema"].get("required", [])
            lines.append(f"  {t['name']:50} params: {', '.join(req) or '(none)'}")
    return "\n".join(lines)
