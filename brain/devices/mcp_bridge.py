from __future__ import annotations

import asyncio
import itertools
import json
import os
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass

MAX_TOOL_OUTPUT_CHARS = 4000


class MCPError(RuntimeError):
    """Raised when a remote MCP server call fails or returns invalid data."""


@dataclass(slots=True)
class MCPTool:
    name: str
    description: str
    input_schema: dict


@dataclass(slots=True)
class MCPToolResult:
    text: str
    is_error: bool = False


def parse_mcp_response(body: str, content_type: str, req_id: int) -> dict:
    """Parse a Streamable-HTTP MCP response (SSE or plain JSON) into a JSON-RPC object."""
    text = body.replace("\r\n", "\n").strip()
    if not text:
        raise MCPError("Empty response from MCP server.")

    candidates: list[dict] = []
    if "application/json" in content_type.lower() or text.startswith("{"):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MCPError(f"Invalid JSON from MCP server: {text[:200]}") from exc
        if isinstance(parsed, dict):
            candidates.append(parsed)
    else:
        for block in text.split("\n\n"):
            data_lines: list[str] = []
            for line in block.splitlines():
                if line.startswith("data:"):
                    val = line[5:]
                    if val.startswith(" "):
                        val = val[1:]
                    data_lines.append(val)
            if not data_lines:
                continue
            raw = "\n".join(data_lines).strip()
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError as exc:
                raise MCPError(f"Invalid SSE JSON payload from MCP server: {raw[:200]}") from exc
            if isinstance(parsed, dict):
                candidates.append(parsed)

    message = next((c for c in candidates if c.get("id") == req_id), None)
    if message is None:
        message = next((c for c in candidates if "result" in c or "error" in c), None)
    if message is None:
        raise MCPError(f"No JSON-RPC response found in MCP body: {text[:200]}")

    if "error" in message and message["error"] is not None:
        err = message["error"]
        if isinstance(err, dict):
            raise MCPError(f"MCP error {err.get('code')}: {err.get('message', err)}")
        raise MCPError(f"MCP error: {err}")

    result = message.get("result")
    if not isinstance(result, dict):
        raise MCPError(f"MCP response missing result object: {message!r}")
    return result


def _format_prop_type(prop: dict) -> str:
    if "enum" in prop and isinstance(prop["enum"], list):
        return "|".join(json.dumps(v) for v in prop["enum"])
    if "anyOf" in prop and isinstance(prop["anyOf"], list):
        parts = [
            _format_prop_type(sub)
            for sub in prop["anyOf"]
            if isinstance(sub, dict) and sub.get("type") != "null"
        ]
        return "|".join(dict.fromkeys(parts)) or "any"
    prop_type = prop.get("type")
    if isinstance(prop_type, list):
        return "|".join(t for t in prop_type if t != "null") or "any"
    return str(prop_type or "any")


def format_tools_for_prompt(tools: Sequence[MCPTool]) -> str:
    lines: list[str] = []
    for tool in tools:
        schema = tool.input_schema if isinstance(tool.input_schema, dict) else {}
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        required = set(schema.get("required") or [])
        args: list[str] = []
        for name, prop in props.items():
            if not isinstance(prop, dict):
                continue
            type_str = _format_prop_type(prop)
            suffix = " [required]" if name in required else ""
            marker = "" if name in required else "?"
            args.append(f"{name}{marker}: {type_str}{suffix}")
        desc = " ".join(tool.description.split())
        first_sentence = desc.split(". ")[0].rstrip(".")
        if len(first_sentence) > 140:
            first_sentence = first_sentence[:137] + "..."
        sig = f"{tool.name}({', '.join(args)})"
        lines.append(f"- {sig}: {first_sentence}." if first_sentence else f"- {sig}")
    return "\n".join(lines)


class MCPBridge:
    """Stateless Streamable-HTTP client for a remote MCP server (e.g. Windows MCP)."""

    def __init__(
        self,
        url: str,
        token: str = "",
        *,
        list_timeout: float = 3.0,
        call_timeout: float = 30.0,
        cache_ttl: float = 300.0,
    ) -> None:
        self.url = url.strip()
        self.token = token.strip()
        self.list_timeout = list_timeout
        self.call_timeout = call_timeout
        self.cache_ttl = cache_ttl
        self._id_counter = itertools.count(1)
        self._cached_tools: list[MCPTool] | None = None
        self._cache_expires_at: float = 0.0

    @classmethod
    def from_env(cls) -> MCPBridge | None:
        url = os.getenv("KOVA_PC_MCP_URL", "").strip()
        if not url:
            return None
        token = os.getenv("KOVA_PC_MCP_TOKEN", "").strip()
        return cls(url=url, token=token)

    def _post_rpc_sync(self, method: str, params: dict, timeout: float) -> dict:
        req_id = next(self._id_counter)
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
        }
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"

        request = urllib.request.Request(
            self.url,
            data=payload,
            headers=headers,
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()[:200]
            raise MCPError(f"MCP HTTP {exc.code}: {detail or exc.reason}") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise MCPError(f"MCP connection failed: {exc}") from exc

        return parse_mcp_response(body, content_type, req_id)

    async def list_tools(self) -> list[MCPTool]:
        now = time.monotonic()
        if self._cached_tools is not None and now < self._cache_expires_at:
            return list(self._cached_tools)

        result = await asyncio.to_thread(self._post_rpc_sync, "tools/list", {}, self.list_timeout)
        raw_tools = result.get("tools")
        if not isinstance(raw_tools, list):
            raise MCPError(f"MCP tools/list returned invalid tools: {result!r}")

        tools: list[MCPTool] = []
        for item in raw_tools:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                continue
            schema = item.get("inputSchema") or item.get("parameters") or {}
            tools.append(
                MCPTool(
                    name=item["name"],
                    description=str(item.get("description") or ""),
                    input_schema=schema if isinstance(schema, dict) else {},
                )
            )

        self._cached_tools = tools
        self._cache_expires_at = now + self.cache_ttl
        return list(tools)

    async def call_tool(self, name: str, arguments: dict) -> MCPToolResult:
        result = await asyncio.to_thread(
            self._post_rpc_sync,
            "tools/call",
            {"name": name, "arguments": arguments},
            self.call_timeout,
        )
        content = result.get("content")
        parts: list[str] = []
        if isinstance(content, list):
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "text" and isinstance(block.get("text"), str):
                    parts.append(block["text"])
                elif block.get("type") == "image":
                    mime = block.get("mimeType", "image")
                    parts.append(f"[image omitted: {mime}]")
                else:
                    parts.append(json.dumps(block))
        elif content is not None:
            parts.append(str(content))

        text = "\n".join(p for p in parts if p).strip() or "(no output)"
        if len(text) > MAX_TOOL_OUTPUT_CHARS:
            text = text[:MAX_TOOL_OUTPUT_CHARS] + "\n... [truncated]"
        return MCPToolResult(text=text, is_error=bool(result.get("isError", False)))
