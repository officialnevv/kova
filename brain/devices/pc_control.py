from __future__ import annotations

import asyncio
import json
import os
import urllib.error
import urllib.request

from devices.mcp_bridge import pc_mcp_token

DEFAULT_PC_CONTROL_TIMEOUT_SECONDS = 5.0


class PCControlError(RuntimeError):
    """Raised when calling the Windows PC silent control endpoint fails."""


def pc_control_url() -> str | None:
    raw = os.getenv("KOVA_PC_CONTROL_URL", "").strip().rstrip("/")
    return raw or None


def _post_volume_sync(
    base_url: str,
    token: str | None,
    payload: dict[str, object],
    timeout: float,
) -> dict:
    url = f"{base_url.rstrip('/')}/volume"
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"

    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else {"status": "ok"}
    except urllib.error.HTTPError as exc:
        raise PCControlError(f"PC control HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise PCControlError(f"PC control request failed: {exc}") from exc


async def set_pc_volume(
    *,
    app: str | None = None,
    level: float | None = None,
    delta: float | None = None,
    mute: bool | None = None,
    url: str | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_PC_CONTROL_TIMEOUT_SECONDS,
) -> dict:
    base_url = (url if url is not None else pc_control_url()) or ""
    if not base_url:
        raise PCControlError("KOVA_PC_CONTROL_URL is not configured.")
    auth_token = token if token is not None else pc_mcp_token()
    payload = {"app": app, "level": level, "delta": delta, "mute": mute}
    return await asyncio.to_thread(_post_volume_sync, base_url, auth_token, payload, timeout)
