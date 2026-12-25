from __future__ import annotations

import asyncio
import hmac
import ipaddress
import json
import logging
import os
import urllib.error
import urllib.request
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from tools import TOOL_SPECS, UnknownToolError, call_tool

logger = logging.getLogger("kova.laptop_agent")

SERVER_NAME = "kova-laptop-agent"
SERVER_VERSION = "0.1.0"
DEFAULT_PROTOCOL_VERSION = "2025-03-26"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8001
DEFAULT_HEARTBEAT_INTERVAL = 30.0

IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network


def parse_allowed_ips(raw: str | None) -> tuple[IPNetwork, ...]:
    if not raw or not raw.strip():
        return ()
    networks: list[IPNetwork] = []
    for item in raw.split(","):
        entry = item.strip()
        if not entry:
            continue
        networks.append(ipaddress.ip_network(entry, strict=False))
    return tuple(networks)


def is_ip_allowed(client_host: str | None, allowed_networks: tuple[IPNetwork, ...]) -> bool:
    if not allowed_networks:
        return True
    if not client_host:
        return False
    try:
        addr = ipaddress.ip_address(client_host)
    except ValueError:
        return False
    return any(addr in net for net in allowed_networks)


def send_presence_heartbeat(
    brain_url: str,
    *,
    active: bool = True,
    timeout: float = 3.0,
) -> bool:
    base = brain_url.strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False

    body = json.dumps({"device": "laptop", "active": active}).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/presence",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        logger.debug("Presence heartbeat failed: %s", exc)
        return False


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": req_id, "result": result})


def _jsonrpc_error(req_id: Any, code: int, message: str, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}},
        status_code=status_code,
    )


def create_app(
    *,
    token: str | None = None,
    allowed_ips: str | None = None,
    brain_url: str | None = None,
    heartbeat_interval: float | None = None,
    enable_heartbeat: bool = True,
) -> FastAPI:
    expected_token = (
        os.getenv("KOVA_LAPTOP_MCP_TOKEN", "") if token is None else token
    ).strip()
    allowed_networks = parse_allowed_ips(
        os.getenv("KOVA_ALLOWED_IPS", "") if allowed_ips is None else allowed_ips
    )
    effective_brain_url = (
        os.getenv("KOVA_BRAIN_URL", "") if brain_url is None else brain_url
    ).strip()
    interval = (
        float(os.getenv("KOVA_HEARTBEAT_INTERVAL", str(DEFAULT_HEARTBEAT_INTERVAL)))
        if heartbeat_interval is None
        else heartbeat_interval
    )

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if enable_heartbeat and effective_brain_url and interval > 0:
            async def _heartbeat_loop() -> None:
                while True:
                    await asyncio.to_thread(send_presence_heartbeat, effective_brain_url)
                    await asyncio.sleep(interval)

            task = asyncio.create_task(_heartbeat_loop())
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    app = FastAPI(title=SERVER_NAME, version=SERVER_VERSION, lifespan=lifespan)

    def _enforce_ip(request: Request) -> None:
        host = request.client.host if request.client else None
        if not is_ip_allowed(host, allowed_networks):
            raise HTTPException(status_code=403, detail="Client IP not allowed")

    def _enforce_auth(request: Request) -> None:
        # Fail closed whenever token is missing or does not match.
        if not expected_token:
            raise HTTPException(
                status_code=401,
                detail="Server token not configured",
                headers={"WWW-Authenticate": "Bearer"},
            )
        header = request.headers.get("authorization", "")
        scheme, _, provided = header.partition(" ")
        if scheme.lower() != "bearer" or not provided or not hmac.compare_digest(provided, expected_token):
            raise HTTPException(
                status_code=401,
                detail="Invalid or missing Bearer token",
                headers={"WWW-Authenticate": "Bearer"},
            )

    @app.get("/health")
    async def health(request: Request) -> dict[str, str]:
        _enforce_ip(request)
        return {"status": "ok", "service": SERVER_NAME, "version": SERVER_VERSION}

    @app.post("/mcp")
    async def mcp_endpoint(request: Request) -> Response:
        _enforce_ip(request)
        _enforce_auth(request)

        try:
            payload = await request.json()
        except Exception:
            return _jsonrpc_error(None, -32700, "Parse error", status_code=400)

        if not isinstance(payload, dict) or payload.get("jsonrpc") != "2.0" or not isinstance(payload.get("method"), str):
            return _jsonrpc_error(
                payload.get("id") if isinstance(payload, dict) else None,
                -32600,
                "Invalid Request",
                status_code=400,
            )

        method: str = payload["method"]
        params = payload.get("params")
        if params is None:
            params = {}
        elif not isinstance(params, dict):
            return _jsonrpc_error(payload.get("id"), -32602, "params must be an object")

        # JSON-RPC notification (no id): acknowledge per Streamable-HTTP MCP spec.
        if "id" not in payload:
            return Response(status_code=202)

        req_id = payload["id"]

        if method == "initialize":
            client_version = params.get("protocolVersion")
            version = client_version if isinstance(client_version, str) and client_version.strip() else DEFAULT_PROTOCOL_VERSION
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": TOOL_SPECS})

        if method == "tools/call":
            tool_name = params.get("name")
            if not isinstance(tool_name, str) or not tool_name.strip():
                return _jsonrpc_error(req_id, -32602, "Missing tool name")
            tool_args = params.get("arguments")
            try:
                text, is_error = await asyncio.to_thread(call_tool, tool_name, tool_args)
            except UnknownToolError as exc:
                return _jsonrpc_error(req_id, -32602, str(exc))
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": text}],
                    "isError": is_error,
                },
            )

        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    return app


app = create_app()


def main() -> None:
    token = os.getenv("KOVA_LAPTOP_MCP_TOKEN", "").strip()
    if not token:
        raise SystemExit("Refusing to bind: KOVA_LAPTOP_MCP_TOKEN must be set.")

    host = os.getenv("KOVA_LAPTOP_HOST", DEFAULT_HOST).strip() or DEFAULT_HOST
    port = int(os.getenv("KOVA_LAPTOP_PORT", str(DEFAULT_PORT)))
    runtime_app = create_app(token=token)
    uvicorn.run(runtime_app, host=host, port=port)


if __name__ == "__main__":
    main()
