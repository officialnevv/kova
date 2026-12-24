from __future__ import annotations

import asyncio
import os
from urllib.parse import urlparse

DEFAULT_PROBE_TIMEOUT_SECONDS = 1.0


def pc_mcp_url() -> str | None:
    return os.getenv("KOVA_PC_MCP_URL", "").strip() or None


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
