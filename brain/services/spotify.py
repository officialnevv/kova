from __future__ import annotations

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

TOKEN_URL = "https://accounts.spotify.com/api/token"
API_BASE = "https://api.spotify.com/v1"
DEFAULT_TIMEOUT_SECONDS = 10.0

_token_cache: dict[str, object] = {"access_token": None, "expires_at": 0.0}


class SpotifyError(RuntimeError):
    """Raised when Spotify is unconfigured or an API call fails."""


def clear_token_cache() -> None:
    _token_cache["access_token"] = None
    _token_cache["expires_at"] = 0.0


def _credentials() -> tuple[str, str, str] | None:
    cid = os.getenv("SPOTIFY_CLIENT_ID", "").strip()
    secret = os.getenv("SPOTIFY_CLIENT_SECRET", "").strip()
    refresh = os.getenv("SPOTIFY_REFRESH_TOKEN", "").strip()
    if not (cid and secret and refresh):
        return None
    return cid, secret, refresh


def is_configured() -> bool:
    return _credentials() is not None


def get_access_token(*, timeout: float = DEFAULT_TIMEOUT_SECONDS) -> str:
    creds = _credentials()
    if creds is None:
        raise SpotifyError(
            "Spotify is not configured (set SPOTIFY_CLIENT_ID, SPOTIFY_CLIENT_SECRET, SPOTIFY_REFRESH_TOKEN)."
        )

    now = time.monotonic()
    cached = _token_cache.get("access_token")
    expires_at = float(_token_cache.get("expires_at") or 0.0)
    if isinstance(cached, str) and cached and now < expires_at:
        return cached

    cid, secret, refresh = creds
    basic = base64.b64encode(f"{cid}:{secret}".encode("utf-8")).decode("ascii")
    body = urllib.parse.urlencode(
        {"grant_type": "refresh_token", "refresh_token": refresh}
    ).encode("utf-8")
    req = urllib.request.Request(
        TOKEN_URL,
        data=body,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        raise SpotifyError(f"Spotify token HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise SpotifyError(f"Spotify token refresh failed: {exc}") from exc

    token = payload.get("access_token")
    if not isinstance(token, str) or not token:
        raise SpotifyError("Spotify token response missing access_token.")
    expires_in = int(payload.get("expires_in") or 3600)
    _token_cache["access_token"] = token
    _token_cache["expires_at"] = now + max(10, expires_in - 30)
    return token


def _api_request(
    method: str,
    path: str,
    *,
    json_body: dict | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict | None:
    token = get_access_token(timeout=timeout)
    data = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    headers = {"Authorization": f"Bearer {token}"}
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=data if method in {"POST", "PUT"} else None,
        headers=headers,
        method=method,
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace").strip()
            return json.loads(raw) if raw else None
    except urllib.error.HTTPError as exc:
        raise SpotifyError(f"Spotify API HTTP {exc.code}: {exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise SpotifyError(f"Spotify API request failed: {exc}") from exc


def play(query: str | None = None) -> dict[str, object]:
    try:
        if query and query.strip():
            qs = urllib.parse.urlencode({"q": query.strip(), "type": "track", "limit": 1})
            search = _api_request("GET", f"/search?{qs}") or {}
            items = search.get("tracks", {}).get("items", []) if isinstance(search, dict) else []
            if not items or not isinstance(items[0], dict) or not items[0].get("uri"):
                return {"ok": False, "error": f"No track found for {query.strip()!r}."}
            uri = items[0]["uri"]
            _api_request("PUT", "/me/player/play", json_body={"uris": [uri]})
            return {"ok": True, "status": "playing", "uri": uri, "track": items[0].get("name")}
        _api_request("PUT", "/me/player/play")
        return {"ok": True, "status": "playing"}
    except SpotifyError as exc:
        return {"ok": False, "error": str(exc)}


def pause() -> dict[str, object]:
    try:
        _api_request("PUT", "/me/player/pause")
        return {"ok": True, "status": "paused"}
    except SpotifyError as exc:
        return {"ok": False, "error": str(exc)}


def next_track() -> dict[str, object]:
    try:
        _api_request("POST", "/me/player/next")
        return {"ok": True, "status": "next"}
    except SpotifyError as exc:
        return {"ok": False, "error": str(exc)}


def previous_track() -> dict[str, object]:
    try:
        _api_request("POST", "/me/player/previous")
        return {"ok": True, "status": "previous"}
    except SpotifyError as exc:
        return {"ok": False, "error": str(exc)}


def set_volume(percent: int) -> dict[str, object]:
    clamped = max(0, min(100, int(percent)))
    try:
        _api_request("PUT", f"/me/player/volume?volume_percent={clamped}")
        return {"ok": True, "status": "volume_set", "percent": clamped}
    except SpotifyError as exc:
        return {"ok": False, "error": str(exc)}


def dispatch_spotify_action(payload: dict) -> dict[str, object]:
    cmd = str(payload.get("command") or "").strip().lower()
    if cmd == "play":
        query = payload.get("query")
        return play(query if isinstance(query, str) else None)
    if cmd == "pause":
        return pause()
    if cmd in {"next", "next_track", "skip"}:
        return next_track()
    if cmd in {"previous", "previous_track", "prev"}:
        return previous_track()
    if cmd in {"volume", "set_volume"}:
        raw_pct = payload.get("percent")
        if raw_pct is None or isinstance(raw_pct, bool):
            return {"ok": False, "error": "Spotify volume command requires percent."}
        return set_volume(int(raw_pct))
    return {"ok": False, "error": f"Unknown Spotify command: {cmd!r}"}
