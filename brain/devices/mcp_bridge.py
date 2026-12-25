from __future__ import annotations

import asyncio
import base64
import binascii
import json
import os
import urllib.error
import urllib.request
from urllib.parse import urlparse

DEFAULT_PROBE_TIMEOUT_SECONDS = 1.0
DEFAULT_SCREENSHOT_TIMEOUT_SECONDS = 15.0


class MCPBridgeError(RuntimeError):
    """Raised when calling the Windows PC MCP server fails."""


def pc_mcp_url() -> str | None:
    return os.getenv("KOVA_PC_MCP_URL", "").strip() or None


def pc_mcp_token() -> str | None:
    return os.getenv("KOVA_PC_MCP_TOKEN", "").strip() or None


async def is_pc_online(
    url: str | None = None,
    *,
    timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
) -> bool:
    """Fast TCP reachability probe for the configured Windows PC MCP endpoint."""
    target = (url if url is not None else pc_mcp_url()) or ""
    if not target:
        return False

    parsed = urlparse(target)
    host = parsed.hostname
    if not host:
        return False
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout,
        )
    except (OSError, asyncio.TimeoutError):
        return False

    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


def _parse_mcp_payload(raw: str) -> dict:
    text = raw.strip()
    if not text:
        raise MCPBridgeError("MCP server returned an empty response.")

    if text.startswith("{"):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError as exc:
            raise MCPBridgeError(f"Invalid JSON from MCP server: {exc}") from exc
        if isinstance(payload, dict):
            return payload
        raise MCPBridgeError("MCP JSON response was not an object.")

    # Parse SSE stream (`data: {...}`) and return the JSON-RPC result/error frame.
    events: list[str] = []
    data_lines: list[str] = []
    for line in text.splitlines():
        if not line.strip():
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines.clear()
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    if data_lines:
        events.append("\n".join(data_lines))

    parsed_dicts: list[dict] = []
    for event_data in events:
        if not event_data or event_data == "[DONE]":
            continue
        try:
            obj = json.loads(event_data)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            if "result" in obj or "error" in obj:
                return obj
            parsed_dicts.append(obj)

    if parsed_dicts:
        return parsed_dicts[-1]
    raise MCPBridgeError("MCP SSE response did not contain a valid JSON-RPC payload.")


def _extract_screenshot(payload: dict) -> tuple[bytes, str]:
    if payload.get("error"):
        raise MCPBridgeError(f"MCP Screenshot error: {payload['error']}")

    result = payload.get("result")
    content = result.get("content") if isinstance(result, dict) else None
    if not isinstance(content, list):
        raise MCPBridgeError("MCP Screenshot response missing result.content.")

    image_item = next(
        (
            item
            for item in content
            if isinstance(item, dict)
            and item.get("type") == "image"
            and isinstance(item.get("data"), str)
        ),
        None,
    )
    if image_item is None:
        raise MCPBridgeError("MCP Screenshot response contained no image block.")

    raw_b64 = image_item["data"].strip()
    if raw_b64.startswith("data:") and "," in raw_b64:
        raw_b64 = raw_b64.split(",", 1)[1].strip()

    try:
        image_bytes = base64.b64decode(raw_b64, validate=False)
    except (ValueError, binascii.Error) as exc:
        raise MCPBridgeError(f"Invalid base64 image from MCP server: {exc}") from exc
    if not image_bytes:
        raise MCPBridgeError("MCP Screenshot returned empty image data.")

    mime = str(image_item.get("mimeType") or image_item.get("mime_type") or "").lower()
    if "jpeg" in mime or "jpg" in mime:
        ext = "jpg"
    elif "png" in mime:
        ext = "png"
    elif image_bytes.startswith(b"\xff\xd8\xff"):
        ext = "jpg"
    else:
        ext = "png"

    return image_bytes, ext


def _call_screenshot_sync(
    url: str,
    token: str | None,
    timeout: float,
) -> tuple[bytes, str]:
    body = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "Screenshot", "arguments": {}},
        }
    ).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        raise MCPBridgeError(f"MCP HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise MCPBridgeError(f"MCP request failed: {exc}") from exc

    return _extract_screenshot(_parse_mcp_payload(raw))


async def capture_pc_screenshot(
    url: str | None = None,
    token: str | None = None,
    *,
    timeout: float = DEFAULT_SCREENSHOT_TIMEOUT_SECONDS,
) -> tuple[bytes, str]:
    """Call Windows MCP Screenshot tool and return (image_bytes, 'png' | 'jpg')."""
    target = (url if url is not None else pc_mcp_url()) or ""
    if not target:
        raise MCPBridgeError("KOVA_PC_MCP_URL is not configured.")
    auth_token = token if token is not None else pc_mcp_token()
    return await asyncio.to_thread(_call_screenshot_sync, target, auth_token, timeout)
