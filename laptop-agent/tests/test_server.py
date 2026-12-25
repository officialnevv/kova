from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

import server
import tools

TOKEN = "test-secret-token-123"
AUTH_HEADERS = {"Authorization": f"Bearer {TOKEN}"}


def _rpc(method: str, params: dict[str, Any] | None = None, req_id: int | str = 1) -> dict[str, Any]:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
    if params is not None:
        body["params"] = params
    return body


def _make_client(
    *,
    token: str | None = TOKEN,
    allowed_ips: str | None = "",
    enable_heartbeat: bool = False,
) -> TestClient:
    app = server.create_app(
        token=token,
        allowed_ips=allowed_ips,
        enable_heartbeat=enable_heartbeat,
    )
    return TestClient(app)


def test_health_endpoint() -> None:
    client = _make_client()
    resp = client.get("/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "ok"
    assert resp.json()["service"] == "kova-laptop-agent"


def test_auth_fails_closed_missing_wrong_or_unconfigured_token() -> None:
    client = _make_client()
    payload = _rpc("tools/list")

    # Missing header -> 401
    assert client.post("/mcp", json=payload).status_code == 401
    # Wrong scheme / wrong token -> 401
    assert client.post("/mcp", json=payload, headers={"Authorization": "Basic abc"}).status_code == 401
    assert client.post("/mcp", json=payload, headers={"Authorization": "Bearer wrong"}).status_code == 401
    # Correct token -> 200
    assert client.post("/mcp", json=payload, headers=AUTH_HEADERS).status_code == 200

    # Server without configured token still fails closed -> 401
    unconfigured = _make_client(token="")
    assert unconfigured.post("/mcp", json=payload, headers=AUTH_HEADERS).status_code == 401


def test_main_refuses_to_bind_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KOVA_LAPTOP_MCP_TOKEN", raising=False)
    with pytest.raises(SystemExit, match="KOVA_LAPTOP_MCP_TOKEN"):
        server.main()


def test_ip_allowlist_blocks_and_allows_tailscale_ips() -> None:
    app = server.create_app(
        token=TOKEN,
        allowed_ips="100.71.26.49, 100.64.0.0/16",
        enable_heartbeat=False,
    )

    async def _exercise() -> None:
        # Disallowed IP -> 403 on both /health and /mcp
        blocked_transport = httpx.ASGITransport(app=app, client=("192.168.1.50", 54321))
        async with httpx.AsyncClient(transport=blocked_transport, base_url="http://test") as client:
            assert (await client.get("/health")).status_code == 403
            assert (await client.post("/mcp", json=_rpc("tools/list"), headers=AUTH_HEADERS)).status_code == 403

        # Exact allowed Tailscale IP -> 200
        allowed_transport = httpx.ASGITransport(app=app, client=("100.71.26.49", 54321))
        async with httpx.AsyncClient(transport=allowed_transport, base_url="http://test") as client:
            assert (await client.get("/health")).status_code == 200
            resp = await client.post("/mcp", json=_rpc("tools/list"), headers=AUTH_HEADERS)
            assert resp.status_code == 200

        # CIDR allowed IP -> 200
        cidr_transport = httpx.ASGITransport(app=app, client=("100.64.12.9", 54321))
        async with httpx.AsyncClient(transport=cidr_transport, base_url="http://test") as client:
            assert (await client.get("/health")).status_code == 200

    asyncio.run(_exercise())


def test_mcp_initialize_notification_and_tools_list() -> None:
    client = _make_client()

    init_resp = client.post(
        "/mcp",
        json=_rpc("initialize", {"protocolVersion": "2025-03-26", "clientInfo": {"name": "test"}}),
        headers=AUTH_HEADERS,
    )
    assert init_resp.status_code == 200
    init_body = init_resp.json()
    assert init_body["jsonrpc"] == "2.0"
    assert init_body["result"]["protocolVersion"] == "2025-03-26"
    assert init_body["result"]["serverInfo"]["name"] == "kova-laptop-agent"

    # Notification without id -> 202 Accepted
    notif_resp = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        headers=AUTH_HEADERS,
    )
    assert notif_resp.status_code == 202

    # tools/list returns all 5 expected tools
    list_resp = client.post("/mcp", json=_rpc("tools/list"), headers=AUTH_HEADERS)
    assert list_resp.status_code == 200
    names = {t["name"] for t in list_resp.json()["result"]["tools"]}
    assert names == {"shell", "files", "git_status", "clipboard", "system_stats"}

    # Unknown tool -> JSON-RPC -32602
    unknown_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "nonexistent", "arguments": {}}),
        headers=AUTH_HEADERS,
    )
    assert unknown_resp.json()["error"]["code"] == -32602

    # Unknown method -> JSON-RPC -32601
    bad_method = client.post("/mcp", json=_rpc("unknown/method"), headers=AUTH_HEADERS)
    assert bad_method.json()["error"]["code"] == -32601

    # Invalid JSON -> 400 with -32700
    bad_json = client.post("/mcp", content="{bad", headers={**AUTH_HEADERS, "Content-Type": "application/json"})
    assert bad_json.status_code == 400
    assert bad_json.json()["error"]["code"] == -32700


def test_tool_shell_execution_truncation_and_timeout(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = _make_client()

    def fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[:2] == ["bash", "-lc"]
        assert kwargs["cwd"] == str(tmp_path)
        return subprocess.CompletedProcess(cmd, 0, stdout="x" * (tools.MAX_OUTPUT_CHARS + 50), stderr="")

    monkeypatch.setattr(tools.subprocess, "run", fake_run)
    resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "shell", "arguments": {"command": "echo hi", "cwd": str(tmp_path)}}),
        headers=AUTH_HEADERS,
    )
    result = resp.json()["result"]
    assert result["isError"] is False
    data = json.loads(result["content"][0]["text"])
    assert data["exit_code"] == 0
    assert data["truncated"] is True
    assert data["stdout"].endswith("...[truncated]")

    def fake_timeout(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=kwargs["timeout"], output="partial", stderr="")

    monkeypatch.setattr(tools.subprocess, "run", fake_timeout)
    t_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "shell", "arguments": {"command": "sleep 99", "timeout": 1}}),
        headers=AUTH_HEADERS,
    )
    t_result = t_resp.json()["result"]
    assert t_result["isError"] is True
    assert json.loads(t_result["content"][0]["text"])["timed_out"] is True


def test_tool_files_write_read_and_list(tmp_path: Path) -> None:
    client = _make_client()
    file_path = tmp_path / "sub" / "note.txt"

    # Write
    w_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "files", "arguments": {"action": "write", "path": str(file_path), "content": "hello kova"}}),
        headers=AUTH_HEADERS,
    )
    assert w_resp.json()["result"]["isError"] is False
    assert file_path.read_text(encoding="utf-8") == "hello kova"

    # Read with small cap -> truncated
    r_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "files", "arguments": {"action": "read", "path": str(file_path), "max_bytes": 5}}),
        headers=AUTH_HEADERS,
    )
    r_data = json.loads(r_resp.json()["result"]["content"][0]["text"])
    assert r_data["content"] == "hello"
    assert r_data["truncated"] is True

    # List
    l_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "files", "arguments": {"action": "list", "path": str(tmp_path / "sub")}}),
        headers=AUTH_HEADERS,
    )
    l_data = json.loads(l_resp.json()["result"]["content"][0]["text"])
    assert [e["name"] for e in l_data["entries"]] == ["note.txt"]


def test_tool_git_status(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client = _make_client()

    def fake_git(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "git"
        if "status" in cmd:
            return subprocess.CompletedProcess(cmd, 0, stdout="## main...origin/main\n M server.py\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="a1b2c3d feat: laptop agent\n", stderr="")

    monkeypatch.setattr(tools.subprocess, "run", fake_git)
    resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "git_status", "arguments": {"path": str(tmp_path), "commits": 5}}),
        headers=AUTH_HEADERS,
    )
    result = resp.json()["result"]
    assert result["isError"] is False
    data = json.loads(result["content"][0]["text"])
    assert data["branch"] == "main...origin/main"
    assert "M server.py" in data["status"]
    assert data["recent_commits"] == ["a1b2c3d feat: laptop agent"]


def test_tool_clipboard_wayland_x11_and_brain_sync(monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_client()
    clip_state = {"value": "initial clip"}
    brain_state = {"value": "from-pc"}

    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    monkeypatch.setattr(tools.shutil, "which", lambda name: f"/usr/bin/{name}" if name in {"wl-paste", "wl-copy"} else None)

    def fake_clip_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "wl-paste":
            return subprocess.CompletedProcess(cmd, 0, stdout=clip_state["value"], stderr="")
        if cmd[0] == "wl-copy":
            clip_state["value"] = kwargs["input"]
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        raise AssertionError(f"Unexpected cmd: {cmd}")

    class _FakeResp:
        def __init__(self, body: bytes, status: int = 200) -> None:
            self._body = body
            self.status = status

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def fake_urlopen(req: Any, timeout: float = 5.0) -> _FakeResp:
        if req.get_method() == "POST":
            payload = json.loads(req.data.decode("utf-8"))
            brain_state["value"] = payload["text"]
            return _FakeResp(b'{"status":"ok"}', 200)
        return _FakeResp(json.dumps({"text": brain_state["value"]}).encode("utf-8"), 200)

    monkeypatch.setattr(tools.subprocess, "run", fake_clip_run)
    monkeypatch.setattr(tools.urllib.request, "urlopen", fake_urlopen)

    # Read local clipboard
    r_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "clipboard", "arguments": {"action": "read"}}),
        headers=AUTH_HEADERS,
    )
    r_data = json.loads(r_resp.json()["result"]["content"][0]["text"])
    assert r_data["backend"] == "wayland"
    assert r_data["text"] == "initial clip"

    # Write + sync to Brain
    w_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "clipboard", "arguments": {"action": "write", "text": "synced-text", "sync": True}}),
        headers=AUTH_HEADERS,
    )
    w_data = json.loads(w_resp.json()["result"]["content"][0]["text"])
    assert w_data["brain_sync"]["synced"] is True
    assert clip_state["value"] == "synced-text"
    assert brain_state["value"] == "synced-text"

    # Pull from Brain -> updates local clipboard
    brain_state["value"] = "copied-on-windows-pc"
    p_resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "clipboard", "arguments": {"action": "pull"}}),
        headers=AUTH_HEADERS,
    )
    p_data = json.loads(p_resp.json()["result"]["content"][0]["text"])
    assert p_data["text"] == "copied-on-windows-pc"
    assert clip_state["value"] == "copied-on-windows-pc"

    # X11 fallback detection when WAYLAND_DISPLAY is unset
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(tools.shutil, "which", lambda name: "/usr/bin/xclip" if name == "xclip" else None)
    backend, read_cmd, write_cmd = tools._detect_clipboard_backend()
    assert backend == "xclip"
    assert read_cmd[0] == "xclip" and write_cmd[0] == "xclip"


def test_tool_system_stats_and_linux_parsers(tmp_path: Path) -> None:
    # End-to-end tool call works cleanly cross-platform (Windows & Linux)
    client = _make_client()
    resp = client.post(
        "/mcp",
        json=_rpc("tools/call", {"name": "system_stats", "arguments": {"disk_path": str(tmp_path)}}),
        headers=AUTH_HEADERS,
    )
    result = resp.json()["result"]
    assert result["isError"] is False
    data = json.loads(result["content"][0]["text"])
    assert data["disk"]["total_gb"] > 0
    assert data["disk"]["free_gb"] >= 0
    assert "cpu" in data and "battery" in data and "memory" in data

    # Verify Linux sysfs battery + /proc/meminfo parsers directly
    bat_dir = tmp_path / "power_supply" / "BAT0"
    bat_dir.mkdir(parents=True)
    (bat_dir / "capacity").write_text("84\n", encoding="utf-8")
    (bat_dir / "status").write_text("Charging\n", encoding="utf-8")
    bat = tools._read_battery_stats(tmp_path / "power_supply")
    assert bat == {"device": "BAT0", "percent": 84, "status": "Charging", "charging": True}

    meminfo = tmp_path / "meminfo"
    meminfo.write_text("MemTotal:       16384000 kB\nMemAvailable:    8192000 kB\n", encoding="utf-8")
    mem = tools._read_memory_stats(meminfo)
    assert mem is not None
    assert mem["used_percent"] == 50.0


def test_presence_heartbeat_posts_expected_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _OkResp:
        status = 200

        def __enter__(self) -> _OkResp:
            return self

        def __exit__(self, *args: object) -> None:
            pass

    def fake_urlopen(req: Any, timeout: float = 3.0) -> _OkResp:
        captured["url"] = req.full_url
        captured["body"] = json.loads(req.data.decode("utf-8"))
        return _OkResp()

    monkeypatch.setattr(server.urllib.request, "urlopen", fake_urlopen)
    assert server.send_presence_heartbeat("http://100.71.26.49:8000") is True
    assert captured == {
        "url": "http://100.71.26.49:8000/presence",
        "body": {"device": "laptop", "active": True},
    }
