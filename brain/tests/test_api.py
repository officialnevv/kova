from __future__ import annotations

import asyncio
import json
import sqlite3
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import llm
import main
from devices.mcp_bridge import (
    MCPBridge,
    MCPError,
    MCPTool,
    MCPToolResult,
    format_tools_for_prompt,
    parse_mcp_response,
)
from llm import (
    KovaReply,
    LLMError,
    LLMTimeoutError,
    MemoryUpdates,
    build_prompt,
)
from memory import (
    EVENT_LIMIT,
    Event,
    Fact,
    Memory,
    NewMemory,
    NewTask,
    Task,
    TaskUpdate,
    apply_memory_updates,
    list_facts,
    list_memories,
    list_tasks,
    recent_events,
    record_exchange,
    search_memories,
)

client = TestClient(main.app)


def _empty_updates() -> MemoryUpdates:
    return MemoryUpdates([], [], [], [], [])


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "brain.db"
    monkeypatch.setattr(main, "DB_PATH", db_path)
    monkeypatch.setattr(main, "PC_BRIDGE", None)

    async def noop_extract(*args, **kwargs) -> MemoryUpdates:
        return _empty_updates()

    monkeypatch.setattr(main, "extract_memory_updates", noop_extract)
    return db_path


def test_health() -> None:
    response = client.get("/health")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["model"] == main.DEFAULT_MODEL


def test_ask_returns_spoken_reply(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        assert text == "What is 2 + 2?"
        assert source == "pc"
        assert kwargs["history"] == []
        assert kwargs["facts"] == []
        assert kwargs["tasks"] == []
        assert kwargs["memories"] == []
        assert kwargs["tools"] == []
        assert kwargs["pc_status"] is None
        return KovaReply(speech="Four.", subtitle="4")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    response = client.post("/ask", json={"text": "What is 2 + 2?", "source": "pc"})
    assert response.status_code == 200
    assert response.json() == {"speech": "Four.", "subtitle": "4"}


def test_ask_returns_silent_reply(monkeypatch: pytest.MonkeyPatch, isolated_env: Path) -> None:
    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        return KovaReply(speech=None, subtitle="Music paused")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    response = client.post("/ask", json={"text": "pause music", "source": "pc"})
    assert response.status_code == 200
    assert response.json() == {"speech": None, "subtitle": "Music paused"}

    events = recent_events(db_path=isolated_env)
    assert [(e.role, e.source, e.content) for e in events] == [
        ("user", "pc", "pause music"),
        ("assistant", "pc", "[silent: Music paused]"),
    ]


def test_ask_rejects_blank_text() -> None:
    response = client.post("/ask", json={"text": "   "})
    assert response.status_code == 422


def test_ask_handles_llm_error_without_saving(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        raise LLMError("agy failed")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    response = client.post("/ask", json={"text": "hello"})
    assert response.status_code == 502
    assert "agy failed" in response.json()["detail"]
    assert recent_events(db_path=isolated_env) == []


def test_ask_handles_llm_timeout_without_saving(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        raise LLMTimeoutError("timed out")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    response = client.post("/ask", json={"text": "hello"})
    assert response.status_code == 504
    assert "timed out" in response.json()["detail"]
    assert recent_events(db_path=isolated_env) == []


def test_ask_shares_context_across_devices(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    seen_histories: list[list[Event]] = []

    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        seen_histories.append(list(kwargs["history"]))
        if source == "phone":
            return KovaReply(speech="Got it, mechanical keyboard for Sami.", subtitle="Noted Sami's gift")
        return KovaReply(speech="A mechanical keyboard.", subtitle="Sami's gift")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    r1 = client.post(
        "/ask",
        json={"text": "Remember Sami's birthday gift is a mechanical keyboard", "source": "phone"},
    )
    assert r1.status_code == 200

    r2 = client.post(
        "/ask",
        json={"text": "What gift did I mention for Sami?", "source": "pc"},
    )
    assert r2.status_code == 200

    assert seen_histories[0] == []
    assert [(e.role, e.source, e.content) for e in seen_histories[1]] == [
        ("user", "phone", "Remember Sami's birthday gift is a mechanical keyboard"),
        ("assistant", "phone", "Got it, mechanical keyboard for Sami."),
    ]
    assert len(recent_events(db_path=isolated_env)) == 4


def test_events_rolling_window_caps_at_limit(isolated_env: Path) -> None:
    for i in range(15):
        record_exchange(f"u{i}", f"a{i}", source="cli", db_path=isolated_env)

    events = recent_events(db_path=isolated_env)
    assert len(events) == EVENT_LIMIT
    assert events[0].content == "a2"
    assert events[-1].content == "a14"
    assert [e.id for e in events] == sorted(e.id for e in events)


def test_facts_upsert_update_and_delete(isolated_env: Path) -> None:
    apply_memory_updates(
        fact_upserts=[("Sami Birthday Gift", "Mechanical keyboard"), ("user_dog", "Milo")],
        db_path=isolated_env,
    )
    assert [(f.key, f.value) for f in list_facts(db_path=isolated_env)] == [
        ("sami_birthday_gift", "Mechanical keyboard"),
        ("user_dog", "Milo"),
    ]

    apply_memory_updates(
        fact_upserts=[("sami_birthday_gift", "Noise-canceling headphones")],
        fact_deletes=["user_dog"],
        db_path=isolated_env,
    )
    assert [(f.key, f.value) for f in list_facts(db_path=isolated_env)] == [
        ("sami_birthday_gift", "Noise-canceling headphones"),
    ]


def test_memories_fts5_search_stemming_ranking_and_safety(isolated_env: Path) -> None:
    apply_memory_updates(
        memories_add=[
            NewMemory(
                topic="Sami birthday gift brainstorm",
                summary="Decided on noise-canceling headphones for Sami instead of a keyboard.",
                tags=["sami", "birthday", "gift", "present", "headphones", "shopping"],
            ),
            NewMemory(
                topic="Weekend camping checklist",
                summary="Need tent stakes, stove fuel, and warm sleeping bags.",
                tags=["camping", "outdoors", "gear", "weekend", "trip"],
            ),
        ],
        db_path=isolated_env,
    )

    assert len(list_memories(db_path=isolated_env)) == 2

    hits = search_memories("What gifts did I pick for Sami's birthday? (AND OR NOT -foo:bar)", db_path=isolated_env)
    assert len(hits) == 1
    assert hits[0].topic == "Sami birthday gift brainstorm"
    assert search_memories("What is that?!", db_path=isolated_env) == []


def test_tasks_create_update_and_filter(isolated_env: Path) -> None:
    apply_memory_updates(
        tasks_add=[
            NewTask(
                description="Send PDF notes",
                person="Sami",
                source_app="whatsapp",
                due_at="tonight 9pm",
                reply_handle="wa:thread-1",
            ),
            NewTask(description="Pay electricity bill", due_at="Friday"),
        ],
        db_path=isolated_env,
    )

    open_tasks = list_tasks(status="open", db_path=isolated_env)
    assert len(open_tasks) == 2
    assert open_tasks[0].person == "Sami"
    assert open_tasks[0].source_app == "whatsapp"
    assert open_tasks[0].reply_handle == "wa:thread-1"

    apply_memory_updates(
        tasks_update=[
            TaskUpdate(id=open_tasks[0].id, status="done"),
            TaskUpdate(id=open_tasks[1].id, status="bogus_status", due_at="Monday"),
        ],
        db_path=isolated_env,
    )

    remaining = list_tasks(status="open", db_path=isolated_env)
    assert [(t.id, t.description, t.due_at, t.status) for t in remaining] == [
        (open_tasks[1].id, "Pay electricity bill", "Monday", "open")
    ]
    all_tasks = list_tasks(status=None, db_path=isolated_env)
    assert [(t.description, t.status) for t in all_tasks] == [
        ("Send PDF notes", "done"),
        ("Pay electricity bill", "open"),
    ]


def test_single_background_pass_updates_all_stores_and_injects_context(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    extract_calls = 0
    seen_context: list[dict[str, object]] = []

    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        seen_context.append(
            {
                "facts": [(f.key, f.value) for f in kwargs["facts"]],
                "tasks": [(t.id, t.description, t.status) for t in kwargs["tasks"]],
                "memories": [m.topic for m in kwargs["memories"]],
            }
        )
        return KovaReply(speech="Got it.", subtitle="Noted")

    async def fake_extract(
        user_text: str, assistant_text: str, *, source="cli", facts=(), tasks=(), history=()
    ) -> MemoryUpdates:
        nonlocal extract_calls
        extract_calls += 1
        if "PDF notes" in user_text:
            return MemoryUpdates(
                facts_upsert=[("sami_class", "Distributed Systems")],
                facts_delete=[],
                memories_add=[
                    NewMemory(
                        topic="Sami study notes request",
                        summary="Sami asked for the Distributed Systems PDF lecture notes before 9pm.",
                        tags=["sami", "pdf", "notes", "study", "lecture", "class"],
                    )
                ],
                tasks_add=[
                    NewTask(
                        description="Send PDF notes to Sami",
                        person="Sami",
                        source_app="whatsapp",
                        due_at="9pm",
                    )
                ],
                tasks_update=[],
            )
        if "sent the notes" in user_text:
            assert len(tasks) == 1
            return MemoryUpdates(
                facts_upsert=[],
                facts_delete=[],
                memories_add=[],
                tasks_add=[],
                tasks_update=[TaskUpdate(id=tasks[0].id, status="done")],
            )
        return _empty_updates()

    monkeypatch.setattr(main, "ask_kova", fake_ask)
    monkeypatch.setattr(main, "extract_memory_updates", fake_extract)

    assert (
        client.post(
            "/ask",
            json={"text": "Sami asked on WhatsApp for our Distributed Systems PDF notes by 9pm", "source": "phone"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/ask",
            json={"text": "I just sent the notes to Sami", "source": "pc"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/ask",
            json={"text": "Any open tasks left?", "source": "pc"},
        ).status_code
        == 200
    )

    assert extract_calls == 3
    assert seen_context[0] == {"facts": [], "tasks": [], "memories": []}
    assert seen_context[1] == {
        "facts": [("sami_class", "Distributed Systems")],
        "tasks": [(1, "Send PDF notes to Sami", "open")],
        "memories": ["Sami study notes request"],
    }
    assert seen_context[2]["tasks"] == []


def test_background_memory_error_does_not_fail_ask(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        return KovaReply(speech="All good.", subtitle="OK")

    async def failing_extract(*args, **kwargs) -> MemoryUpdates:
        raise LLMError("extractor blew up")

    monkeypatch.setattr(main, "ask_kova", fake_ask)
    monkeypatch.setattr(main, "extract_memory_updates", failing_extract)

    response = client.post("/ask", json={"text": "Remember my favorite color is green"})
    assert response.status_code == 200
    assert response.json() == {"speech": "All good.", "subtitle": "OK"}
    assert list_facts(db_path=isolated_env) == []


def test_build_prompt_includes_facts_tasks_memories_and_events() -> None:
    facts = [Fact("sami_birthday_gift", "Headphones", "2026-12-25T00:00:00Z")]
    tasks = [
        Task(1, "Sami", "whatsapp", "Send PDF notes", "9pm", "open", None, "2026-12-25T00:00:00Z", "2026-12-25T00:00:00Z")
    ]
    memories = [
        Memory(1, "Sami gift idea", "Picked noise-canceling headphones.", "sami gift", "2026-12-25T00:00:00Z")
    ]
    history = [
        Event(1, "user", "phone", "Sami likes tea", "2026-12-25T00:00:00Z"),
        Event(2, "assistant", "phone", "Got it.", "2026-12-25T00:00:01Z"),
    ]
    prompt = build_prompt("What do I owe Sami?", "pc", history, facts, tasks, memories)
    assert "Known facts about the user:\n- sami_birthday_gift: Headphones" in prompt
    assert "Open tasks & reminders:\n- [#1] Send PDF notes (person: Sami, via: whatsapp, due: 9pm)" in prompt
    assert "Relevant past memories:\n- [2026-12-25] Sami gift idea: Picked noise-canceling headphones." in prompt
    assert "[2026-12-25T00:00:00Z | phone] User: Sami likes tea" in prompt
    assert "Current message:\nDevice: pc\nUser: What do I owe Sami?" in prompt


def test_agy_runs_in_isolated_temp_cwd(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = {
                "status": "SUCCESS",
                "structured_output": {"speech": "Hi.", "subtitle": "Greeting"},
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        captured["cwd"] = kwargs.get("cwd")
        return FakeProc()

    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    reply = asyncio.run(llm.ask_kova("hi"))
    assert reply == KovaReply(speech="Hi.", subtitle="Greeting")

    cwd = Path(str(captured["cwd"])).resolve()
    repo_root = Path(__file__).resolve().parents[2]
    assert cwd == (Path(tempfile.gettempdir()) / "kova-agy").resolve()
    assert repo_root not in cwd.parents and cwd != repo_root


def test_extract_memory_updates_parses_structured_output(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_run_agy(prompt: str, schema: dict, *, model: str, timeout: float) -> dict:
        assert "sami_birthday_gift" in prompt
        assert "[#3] Send PDF notes" in prompt
        return {
            "facts_upsert": [{"key": "sami_birthday_gift", "value": "Headphones"}],
            "facts_delete": ["old_key"],
            "memories_add": [
                {"topic": "Gift switch", "summary": "Switched to headphones.", "tags": ["gift", "headphones"]}
            ],
            "tasks_add": [
                {"person": None, "source_app": None, "description": "Order headphones", "due_at": "Friday"}
            ],
            "tasks_update": [
                {"id": 3, "status": "done", "description": None, "due_at": None}
            ],
        }

    monkeypatch.setattr(llm, "_run_agy", fake_run_agy)

    updates = asyncio.run(
        llm.extract_memory_updates(
            "Sent the PDF notes; switching Sami's gift to headphones and remind me to order them Friday",
            "Got it.",
            source="pc",
            facts=[Fact("sami_birthday_gift", "Keyboard", "2026-12-25T00:00:00Z")],
            tasks=[Task(3, "Sami", "whatsapp", "Send PDF notes", "9pm", "open", None, "2026-12-25T00:00:00Z", "2026-12-25T00:00:00Z")],
        )
    )
    assert updates == MemoryUpdates(
        facts_upsert=[("sami_birthday_gift", "Headphones")],
        facts_delete=["old_key"],
        memories_add=[NewMemory("Gift switch", "Switched to headphones.", ["gift", "headphones"])],
        tasks_add=[NewTask(description="Order headphones", person=None, source_app=None, due_at="Friday")],
        tasks_update=[TaskUpdate(id=3, status="done", description=None, due_at=None)],
    )


def test_upgrades_existing_db_with_events_and_facts(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE events (id INTEGER PRIMARY KEY AUTOINCREMENT, role TEXT NOT NULL, source TEXT NOT NULL, content TEXT NOT NULL, created_at TEXT NOT NULL);
        CREATE TABLE facts (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO facts (key, value, updated_at) VALUES ('user_dog', 'Milo', '2026-12-25T00:00:00Z');
        """
    )
    conn.close()

    apply_memory_updates(
        memories_add=[NewMemory("Vet visit", "Milo has annual shots next month.", ["milo", "vet", "dog"])],
        tasks_add=[NewTask(description="Book Milo vet appointment")],
        db_path=db_path,
    )
    assert [(f.key, f.value) for f in list_facts(db_path=db_path)] == [("user_dog", "Milo")]
    assert len(search_memories("Milo vet", db_path=db_path)) == 1
    assert len(list_tasks(db_path=db_path)) == 1


def test_mcp_bridge_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KOVA_PC_MCP_URL", raising=False)
    monkeypatch.delenv("KOVA_PC_MCP_TOKEN", raising=False)
    assert MCPBridge.from_env() is None

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:9999/mcp")
    monkeypatch.setenv("KOVA_PC_MCP_TOKEN", "secret-test-token")
    bridge = MCPBridge.from_env()
    assert bridge is not None
    assert bridge.url == "http://127.0.0.1:9999/mcp"
    assert bridge.token == "secret-test-token"


def test_parse_mcp_sse_and_json_and_errors() -> None:
    sse_body = 'event: message\r\ndata: {"jsonrpc":"2.0","id":1,"result":{"tools":[]}}\r\n\r\n'
    assert parse_mcp_response(sse_body, "text/event-stream", 1) == {"tools": []}

    json_body = '{"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text","text":"ok"}]}}'
    assert parse_mcp_response(json_body, "application/json", 2) == {
        "content": [{"type": "text", "text": "ok"}]
    }

    err_body = 'event: message\ndata: {"jsonrpc":"2.0","id":3,"error":{"code":-32601,"message":"not found"}}\n\n'
    with pytest.raises(MCPError, match="not found"):
        parse_mcp_response(err_body, "text/event-stream", 3)


def test_mcp_bridge_streamable_http_roundtrip_and_auth() -> None:
    requests_seen: list[dict] = []

    class FakeMCPHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def do_POST(self) -> None:
            auth = self.headers.get("Authorization")
            accept = self.headers.get("Accept", "")
            length = int(self.headers.get("Content-Length", "0"))
            req = json.loads(self.rfile.read(length).decode("utf-8"))
            requests_seen.append({"auth": auth, "accept": accept, "req": req})

            if auth != "Bearer test-secret":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b"Unauthorized")
                return

            if req["method"] == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "PowerShell",
                            "description": "Execute PowerShell commands. More details.",
                            "inputSchema": {
                                "type": "object",
                                "properties": {"command": {"type": "string"}},
                                "required": ["command"],
                            },
                        }
                    ]
                }
            else:
                result = {
                    "content": [
                        {"type": "text", "text": "FreeGB: 142.5"},
                        {"type": "image", "data": "AAAA", "mimeType": "image/png"},
                    ],
                    "isError": False,
                }

            sse = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': req['id'], 'result': result})}\n\n"
            body = sse.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = HTTPServer(("127.0.0.1", 0), FakeMCPHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        bridge = MCPBridge(f"http://127.0.0.1:{port}/mcp", token="test-secret")
        tools = asyncio.run(bridge.list_tools())
        assert len(tools) == 1
        assert tools[0].name == "PowerShell"
        assert "PowerShell(command: string [required]): Execute PowerShell commands." in format_tools_for_prompt(tools)

        # Second call hits cache (no extra HTTP request).
        assert len(asyncio.run(bridge.list_tools())) == 1
        assert len(requests_seen) == 1
        assert "application/json" in requests_seen[0]["accept"]
        assert "text/event-stream" in requests_seen[0]["accept"]

        res = asyncio.run(bridge.call_tool("PowerShell", {"command": "Get-PSDrive D"}))
        assert res == MCPToolResult(text="FreeGB: 142.5\n[image omitted: image/png]", is_error=False)
        assert len(requests_seen) == 2

        bad_bridge = MCPBridge(f"http://127.0.0.1:{port}/mcp", token="wrong")
        with pytest.raises(MCPError, match="HTTP 401"):
            asyncio.run(bad_bridge.list_tools())
    finally:
        server.shutdown()
        server.server_close()


def test_ask_executes_pc_tool_and_replies(monkeypatch: pytest.MonkeyPatch) -> None:
    tool_calls: list[tuple[str, dict]] = []

    class FakeBridge:
        async def list_tools(self) -> list[MCPTool]:
            return [
                MCPTool(
                    name="PowerShell",
                    description="Run PowerShell.",
                    input_schema={
                        "type": "object",
                        "properties": {"command": {"type": "string"}},
                        "required": ["command"],
                    },
                )
            ]

        async def call_tool(self, name: str, arguments: dict) -> MCPToolResult:
            tool_calls.append((name, arguments))
            return MCPToolResult(text="FreeGB: 142.5", is_error=False)

    step = 0
    models_used: list[str] = []

    async def fake_run_agy(prompt: str, schema: dict, *, model: str, timeout: float) -> dict:
        nonlocal step
        step += 1
        models_used.append(model)
        if step == 1:
            assert "Windows PC tools (online):" in prompt
            assert "PowerShell(command: string [required])" in prompt
            return {
                "speech": None,
                "subtitle": "Checking D: drive",
                "tool_call": {
                    "name": "PowerShell",
                    "arguments_json": json.dumps({"command": "Get-PSDrive D"}),
                },
            }
        assert "FreeGB: 142.5" in prompt
        return {
            "speech": "You have 142.5 gigabytes free on D drive.",
            "subtitle": "D: drive 142.5 GB free",
            "tool_call": None,
        }

    monkeypatch.setattr(main, "PC_BRIDGE", FakeBridge())
    monkeypatch.setattr(llm, "_run_agy", fake_run_agy)

    response = client.post("/ask", json={"text": "Check free space on D: drive", "source": "phone"})
    assert response.status_code == 200
    assert response.json() == {
        "speech": "You have 142.5 gigabytes free on D drive.",
        "subtitle": "D: drive 142.5 GB free",
    }
    assert tool_calls == [("PowerShell", {"command": "Get-PSDrive D"})]
    assert models_used == [llm.DEFAULT_MODEL, llm.DEFAULT_TOOL_MODEL]


def test_multistep_tool_loop_escalates_model_until_complete(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert llm.MAX_TOOL_STEPS == 10
    assert "ENTIRE user request" in llm.TOOL_RULES_PROMPT
    assert "partial progress" in llm.TOOL_RULES_PROMPT
    assert "single `PowerShell` command" in llm.TOOL_RULES_PROMPT

    tools = [
        MCPTool("App", "Launch apps.", {"type": "object", "properties": {"name": {"type": "string"}}}),
        MCPTool("Type", "Type text.", {"type": "object", "properties": {"text": {"type": "string"}}}),
    ]
    executed: list[tuple[str, dict]] = []
    models_used: list[str] = []

    async def fake_call_tool(name: str, arguments: dict) -> MCPToolResult:
        executed.append((name, arguments))
        return MCPToolResult(text=f"{name} ok")

    async def fake_run_agy(prompt: str, schema: dict, *, model: str, timeout: float) -> dict:
        models_used.append(model)
        if len(models_used) == 1:
            return {"speech": None, "subtitle": "Opening Notepad", "tool_call": {"name": "App", "arguments_json": '{"name":"Notepad"}'}}
        if len(models_used) == 2:
            assert "App ok" in prompt
            return {"speech": None, "subtitle": "Typing note", "tool_call": {"name": "Type", "arguments_json": '{"text":"hello"}'}}
        assert "Type ok" in prompt
        return {"speech": None, "subtitle": "Typed hello in Notepad", "tool_call": None}

    monkeypatch.setattr(llm, "_run_agy", fake_run_agy)

    reply = asyncio.run(
        llm.ask_kova("Open Notepad and type hello", tools=tools, call_tool=fake_call_tool)
    )
    assert reply == KovaReply(speech=None, subtitle="Typed hello in Notepad")
    assert executed == [("App", {"name": "Notepad"}), ("Type", {"text": "hello"})]
    assert models_used == [llm.DEFAULT_MODEL, llm.DEFAULT_TOOL_MODEL, llm.DEFAULT_TOOL_MODEL]


def test_ask_handles_offline_pc_gracefully(monkeypatch: pytest.MonkeyPatch) -> None:
    class OfflineBridge:
        async def list_tools(self) -> list[MCPTool]:
            raise MCPError("connection refused")

        async def call_tool(self, name: str, arguments: dict) -> MCPToolResult:
            raise AssertionError("should not call tools when offline")

    async def fake_run_agy(prompt: str, schema: dict, *, model: str, timeout: float) -> dict:
        assert "Windows PC status: currently offline / unreachable." in prompt
        return {"speech": "Your PC looks offline right now.", "subtitle": "PC offline"}

    monkeypatch.setattr(main, "PC_BRIDGE", OfflineBridge())
    monkeypatch.setattr(llm, "_run_agy", fake_run_agy)

    response = client.post("/ask", json={"text": "Open Notepad", "source": "phone"})
    assert response.status_code == 200
    assert response.json() == {
        "speech": "Your PC looks offline right now.",
        "subtitle": "PC offline",
    }
