from __future__ import annotations

import asyncio
import base64
import json
import socket
import sqlite3
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import llm
import main
from devices import mcp_bridge
from devices.mcp_bridge import (
    MCPBridgeError,
    capture_pc_screenshot,
    is_pc_online,
    pc_mcp_url,
)
from devices.wol import (
    WoLError,
    build_magic_packet,
    parse_mac,
    send_wake_on_lan,
)
from llm import (
    KovaReply,
    LLMError,
    LLMTimeoutError,
    MemoryUpdates,
    NotificationPayload,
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
    monkeypatch.setattr(llm, "_pc_mcp_enabled", None)
    monkeypatch.setenv("KOVA_MEDIA_DIR", str(tmp_path / "media"))
    monkeypatch.delenv("KOVA_PC_MCP_URL", raising=False)
    monkeypatch.delenv("KOVA_PC_MCP_TOKEN", raising=False)
    monkeypatch.delenv("KOVA_PC_MAC", raising=False)
    monkeypatch.delenv("KOVA_PC_BROADCAST", raising=False)
    monkeypatch.delenv("KOVA_TTS_VOICE", raising=False)
    monkeypatch.delenv("KOVA_TTS_RATE", raising=False)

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
        assert kwargs["pc_online"] is None
        return KovaReply(speech="Four.", subtitle="4")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    response = client.post("/ask", json={"text": "What is 2 + 2?", "source": "pc"})
    assert response.status_code == 200
    assert response.json() == {"speech": "Four.", "subtitle": "4", "image_url": None}


def test_ask_returns_silent_reply(monkeypatch: pytest.MonkeyPatch, isolated_env: Path) -> None:
    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        return KovaReply(speech=None, subtitle="Music paused")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    response = client.post("/ask", json={"text": "pause music", "source": "pc"})
    assert response.status_code == 200
    assert response.json() == {"speech": None, "subtitle": "Music paused", "image_url": None}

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
    assert response.json() == {"speech": "All good.", "subtitle": "OK", "image_url": None}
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
        captured["args"] = args
        captured["cwd"] = kwargs.get("cwd")
        return FakeProc()

    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    reply = asyncio.run(llm.ask_kova("hi"))
    assert reply == KovaReply(speech="Hi.", subtitle="Greeting")
    assert "--dangerously-skip-permissions" not in captured["args"]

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


def test_is_pc_online_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    assert pc_mcp_url() is None
    assert asyncio.run(is_pc_online()) is False

    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    open_port = listener.getsockname()[1]
    try:
        monkeypatch.setenv("KOVA_PC_MCP_URL", f"http://127.0.0.1:{open_port}/mcp")
        assert pc_mcp_url() == f"http://127.0.0.1:{open_port}/mcp"
        assert asyncio.run(is_pc_online()) is True
    finally:
        listener.close()

    # Closed port reports offline quickly.
    assert asyncio.run(is_pc_online(f"http://127.0.0.1:{open_port}/mcp", timeout=0.5)) is False


def test_ask_passes_skip_permissions_when_pc_online(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = {
                "status": "SUCCESS",
                "structured_output": {
                    "speech": "You have 142 GB free on D drive.",
                    "subtitle": "D: drive 142 GB free",
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        return FakeProc()

    async def always_online() -> bool:
        return True

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(main, "is_pc_online", always_online)
    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    response = client.post("/ask", json={"text": "Check free space on D: drive", "source": "phone"})
    assert response.status_code == 200
    assert response.json() == {
        "speech": "You have 142 GB free on D drive.",
        "subtitle": "D: drive 142 GB free",
        "image_url": None,
    }

    args = captured["args"]
    assert "--dangerously-skip-permissions" in args
    prompt = args[args.index("-p") + 1]
    assert "windows-pc" in prompt
    assert "ENTIRE user request" in prompt
    assert "local phone/Termux" in prompt


def test_ask_handles_offline_pc_without_skip_permissions(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = {
                "status": "SUCCESS",
                "structured_output": {
                    "speech": "Your PC looks offline right now.",
                    "subtitle": "PC offline",
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        return FakeProc()

    async def always_offline() -> bool:
        return False

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(main, "is_pc_online", always_offline)
    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    response = client.post("/ask", json={"text": "Open Notepad", "source": "phone"})
    assert response.status_code == 200
    assert response.json() == {
        "speech": "Your PC looks offline right now.",
        "subtitle": "PC offline",
        "image_url": None,
    }

    args = captured["args"]
    assert "--dangerously-skip-permissions" not in args
    prompt = args[args.index("-p") + 1]
    assert "Windows PC status: currently offline / unreachable." in prompt
    assert "wake_pc" not in prompt


def test_wol_parse_mac_and_magic_packet() -> None:
    expected = bytes.fromhex("aabbccddeeff")
    assert parse_mac("AA:BB:CC:DD:EE:FF") == expected
    assert parse_mac("aa-bb-cc-dd-ee-ff") == expected

    packet = build_magic_packet("AA:BB:CC:DD:EE:FF")
    assert len(packet) == 102
    assert packet[:6] == b"\xff" * 6
    assert packet[6:] == expected * 16

    for bad in ["", "AABBCCDDEEFF", "AA:BB-CC:DD:EE:FF", "AA:BB:CC:DD:EE", "GG:BB:CC:DD:EE:FF"]:
        with pytest.raises(WoLError):
            parse_mac(bad)


def test_wol_send_uses_env_and_broadcast_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[tuple[bytes, tuple[str, int], list[tuple[int, int, int]]]] = []

    class FakeSocket:
        def __init__(self, family: int, kind: int) -> None:
            assert family == socket.AF_INET
            assert kind == socket.SOCK_DGRAM
            self.opts: list[tuple[int, int, int]] = []

        def __enter__(self) -> FakeSocket:
            return self

        def __exit__(self, *args) -> None:
            return None

        def setsockopt(self, level: int, optname: int, value: int) -> None:
            self.opts.append((level, optname, value))

        def sendto(self, data: bytes, address: tuple[str, int]) -> int:
            sent.append((data, address, list(self.opts)))
            return len(data)

    monkeypatch.setattr("devices.wol.socket.socket", FakeSocket)
    monkeypatch.setenv("KOVA_PC_MAC", "01:23:45:67:89:ab")

    packet = send_wake_on_lan()
    assert len(packet) == 102
    assert sent[0][0] == packet
    assert sent[0][1] == ("255.255.255.255", 9)
    assert (socket.SOL_SOCKET, socket.SO_BROADCAST, 1) in sent[0][2]

    monkeypatch.setenv("KOVA_PC_BROADCAST", "192.168.1.255")
    send_wake_on_lan()
    assert sent[1][1] == ("192.168.1.255", 9)


def test_ask_triggers_wol_when_pc_offline(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}
    wol_calls = 0

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = {
                "status": "SUCCESS",
                "structured_output": {
                    "speech": "Waking your PC now.",
                    "subtitle": "Waking PC",
                    "action": "wake_pc",
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        return FakeProc()

    async def always_offline() -> bool:
        return False

    def fake_wol() -> bytes:
        nonlocal wol_calls
        wol_calls += 1
        return b"\xff" * 102

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setenv("KOVA_PC_MAC", "AA:BB:CC:DD:EE:FF")
    monkeypatch.setattr(main, "is_pc_online", always_offline)
    monkeypatch.setattr(main, "send_wake_on_lan", fake_wol)
    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    response = client.post("/ask", json={"text": "Boot my PC", "source": "phone"})
    assert response.status_code == 200
    assert response.json() == {
        "speech": "Waking your PC now.",
        "subtitle": "Waking PC",
        "image_url": None,
    }
    assert wol_calls == 1

    args = captured["args"]
    prompt = args[args.index("-p") + 1]
    assert 'set `action` to "wake_pc"' in prompt


def test_ask_does_not_expose_or_trigger_wol_when_pc_online(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    wol_calls = 0

    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = {
                "status": "SUCCESS",
                "structured_output": {
                    "speech": "Your PC is already on.",
                    "subtitle": "PC already on",
                    "action": "wake_pc",
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        captured["args"] = args
        return FakeProc()

    async def always_online() -> bool:
        return True

    def fake_wol() -> bytes:
        nonlocal wol_calls
        wol_calls += 1
        return b"\xff" * 102

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setenv("KOVA_PC_MAC", "AA:BB:CC:DD:EE:FF")
    monkeypatch.setattr(main, "is_pc_online", always_online)
    monkeypatch.setattr(main, "send_wake_on_lan", fake_wol)
    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    response = client.post("/ask", json={"text": "Boot my PC", "source": "phone"})
    assert response.status_code == 200
    assert wol_calls == 0

    args = captured["args"]
    prompt = args[args.index("-p") + 1]
    assert "wake_pc" not in prompt


def test_ask_returns_502_when_wol_fails(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    async def always_offline() -> bool:
        return False

    async def fake_ask(*args, **kwargs) -> KovaReply:
        return KovaReply(speech="Waking your PC.", subtitle="Waking PC", action="wake_pc")

    def failing_wol() -> bytes:
        raise WoLError("bad mac")

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setenv("KOVA_PC_MAC", "invalid")
    monkeypatch.setattr(main, "is_pc_online", always_offline)
    monkeypatch.setattr(main, "ask_kova", fake_ask)
    monkeypatch.setattr(main, "send_wake_on_lan", failing_wol)

    response = client.post("/ask", json={"text": "Boot my PC", "source": "phone"})
    assert response.status_code == 502
    assert "bad mac" in response.json()["detail"]
    assert recent_events(db_path=isolated_env) == []


def test_sync_pc_mcp_toggles_only_on_state_transitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, ...]] = []
    online = False

    class FakeProc:
        def __init__(self, args: tuple[str, ...]) -> None:
            self.args = args
            self.returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            if len(self.args) > 1 and self.args[1] == "mcp":
                return b"", b""
            payload = {
                "status": "SUCCESS",
                "structured_output": {
                    "speech": "Done.",
                    "subtitle": "Done",
                    "action": None,
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        return FakeProc(args)

    async def probe() -> bool:
        return online

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(main, "is_pc_online", probe)
    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    # Turn 1 (offline): disables windows-pc before agy -p.
    assert client.post("/ask", json={"text": "Boot my PC", "source": "phone"}).status_code == 200
    assert calls[0][1:4] == ("mcp", "disable", "windows-pc")
    assert calls[1][1] == "-p"

    # Turn 2 (still offline): zero extra mcp toggle calls.
    calls.clear()
    assert client.post("/ask", json={"text": "Still off?", "source": "phone"}).status_code == 200
    assert len(calls) == 1
    assert calls[0][1] == "-p"

    # Turn 3 (transitions online): enables windows-pc before agy -p.
    calls.clear()
    online = True
    assert client.post("/ask", json={"text": "Open Notepad", "source": "phone"}).status_code == 200
    assert calls[0][1:4] == ("mcp", "enable", "windows-pc")
    assert calls[1][1] == "-p"
    assert "--dangerously-skip-permissions" in calls[1]

    # Turn 4 (still online): zero extra mcp toggle calls.
    calls.clear()
    assert client.post("/ask", json={"text": "Check D drive", "source": "phone"}).status_code == 200
    assert len(calls) == 1
    assert calls[0][1] == "-p"


def test_sync_pc_mcp_retries_after_failed_toggle(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts: list[tuple[str, ...]] = []
    fail_first = True

    class FakeProc:
        def __init__(self, rc: int) -> None:
            self.returncode = rc

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b"temporary error" if self.returncode else b""

    async def fake_exec(*args, **kwargs):
        nonlocal fail_first
        attempts.append(args)
        rc = 1 if fail_first else 0
        fail_first = False
        return FakeProc(rc)

    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    asyncio.run(llm.sync_pc_mcp(False))
    assert llm._pc_mcp_enabled is None
    asyncio.run(llm.sync_pc_mcp(False))
    assert llm._pc_mcp_enabled is False
    assert len(attempts) == 2


def test_tts_synthesizes_mp3_and_respects_env(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[str, str, str]] = []

    class FakeCommunicate:
        def __init__(self, text: str, *, voice: str, rate: str) -> None:
            calls.append((text, voice, rate))

        async def stream(self):
            yield {"type": "WordBoundary", "text": "Hello"}
            yield {"type": "audio", "data": b"ID3"}
            yield {"type": "audio", "data": b"\x00\x01MP3"}

    monkeypatch.setattr(main.edge_tts, "Communicate", FakeCommunicate)

    resp = client.post("/tts", json={"text": "  Hello there  "})
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "audio/mpeg"
    assert resp.content == b"ID3\x00\x01MP3"
    assert calls[0] == ("Hello there", "en-US-AndrewNeural", "+5%")

    monkeypatch.setenv("KOVA_TTS_VOICE", "en-US-BrianNeural")
    monkeypatch.setenv("KOVA_TTS_RATE", "+10%")
    resp2 = client.post("/tts", json={"text": "Ready."})
    assert resp2.status_code == 200
    assert calls[1] == ("Ready.", "en-US-BrianNeural", "+10%")


def test_tts_rejects_blank_and_handles_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    assert client.post("/tts", json={"text": "   "}).status_code == 422

    class FailingCommunicate:
        def __init__(self, text: str, *, voice: str, rate: str) -> None:
            pass

        async def stream(self):
            raise RuntimeError("edge socket down")
            yield  # pragma: no cover

    monkeypatch.setattr(main.edge_tts, "Communicate", FailingCommunicate)
    resp = client.post("/tts", json={"text": "Hello"})
    assert resp.status_code == 502
    assert "edge socket down" in resp.json()["detail"]

    class EmptyCommunicate:
        def __init__(self, text: str, *, voice: str, rate: str) -> None:
            pass

        async def stream(self):
            yield {"type": "WordBoundary", "text": "Hello"}

    monkeypatch.setattr(main.edge_tts, "Communicate", EmptyCommunicate)
    resp_empty = client.post("/tts", json={"text": "Hello"})
    assert resp_empty.status_code == 502


def test_system_prompt_includes_stt_correction_guidance() -> None:
    prompt = build_prompt("hey cover play amr diab", "phone")
    assert "speech-to-text" in prompt
    assert '"cover" -> "Kova"' in prompt


def test_capture_pc_screenshot_parses_sse_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    captured_reqs: list[object] = []
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png-data"
    jpg_bytes = b"\xff\xd8\xff\xe0fake-jpg-data"

    sse_payload = (
        "event: message\n"
        "data: "
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "result": {
                    "content": [
                        {"type": "text", "text": "captured"},
                        {
                            "type": "image",
                            "mimeType": "image/png",
                            "data": base64.b64encode(png_bytes).decode("ascii"),
                        },
                    ]
                },
            }
        )
        + "\n\n"
    ).encode("utf-8")

    json_payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "result": {
                "content": [
                    {
                        "type": "image",
                        "mimeType": "image/jpeg",
                        "data": base64.b64encode(jpg_bytes).decode("ascii"),
                    }
                ]
            },
        }
    ).encode("utf-8")

    responses = iter([sse_payload, json_payload])

    class FakeResp:
        def __init__(self, payload: bytes) -> None:
            self._payload = payload

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *args) -> None:
            return None

        def read(self) -> bytes:
            return self._payload

    def fake_urlopen(req, timeout: float):
        captured_reqs.append(req)
        return FakeResp(next(responses))

    monkeypatch.setattr(mcp_bridge.urllib.request, "urlopen", fake_urlopen)

    img, ext = asyncio.run(capture_pc_screenshot("http://127.0.0.1:8000/mcp", "secret-tok"))
    assert img == png_bytes
    assert ext == "png"
    req0 = captured_reqs[0]
    assert req0.get_header("Authorization") == "Bearer secret-tok"
    assert req0.get_header("Accept") == "application/json, text/event-stream"
    body = json.loads(req0.data.decode("utf-8"))
    assert body == {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "Screenshot", "arguments": {}},
    }

    img2, ext2 = asyncio.run(capture_pc_screenshot("http://127.0.0.1:8000/mcp", None))
    assert img2 == jpg_bytes
    assert ext2 == "jpg"
    assert captured_reqs[1].get_header("Authorization") is None

    with pytest.raises(MCPBridgeError):
        asyncio.run(capture_pc_screenshot("", None))


def test_media_endpoint_serves_valid_rejects_traversal_and_prunes(tmp_path: Path) -> None:
    media_dir = tmp_path / "media"
    media_dir.mkdir(parents=True, exist_ok=True)
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret", encoding="utf-8")

    sample_png = b"\x89PNG\r\n\x1a\nhello"
    saved_names = [main._save_media(sample_png, "png") for _ in range(12)]
    remaining = sorted(p.name for p in media_dir.iterdir() if p.is_file())
    assert len(remaining) == main.MAX_MEDIA_FILES
    assert saved_names[-1] in remaining
    assert saved_names[0] not in remaining

    ok = client.get(f"/media/{saved_names[-1]}")
    assert ok.status_code == 200
    assert ok.headers["content-type"] == "image/png"
    assert ok.content == sample_png

    assert client.get("/media/missing.png").status_code == 404
    assert client.get("/media/..%2Fsecret.txt").status_code in (400, 404)
    assert client.get("/media/..%5Csecret.txt").status_code == 400
    assert client.get("/media/bad..name.png").status_code == 400
    assert client.get("/media/bad%20name.png").status_code == 400
    with pytest.raises(main.HTTPException) as exc_info:
        asyncio.run(main.get_media("../secret.txt"))
    assert exc_info.value.status_code == 400


def test_ask_screenshot_pc_saves_media_and_handles_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nscreen-shot"

    async def always_online() -> bool:
        return True

    async def fake_ask(*args, **kwargs) -> KovaReply:
        assert kwargs["pc_online"] is True
        return KovaReply(
            speech="Here is your desktop.",
            subtitle="PC screenshot",
            action="screenshot_pc",
        )

    async def fake_capture() -> tuple[bytes, str]:
        return png_bytes, "png"

    monkeypatch.setenv("KOVA_PC_MCP_URL", "http://127.0.0.1:8000/mcp")
    monkeypatch.setattr(main, "is_pc_online", always_online)
    monkeypatch.setattr(main, "ask_kova", fake_ask)
    monkeypatch.setattr(main, "capture_pc_screenshot", fake_capture)

    resp = client.post("/ask", json={"text": "Show me my PC screen", "source": "phone"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["speech"] == "Here is your desktop."
    assert body["subtitle"] == "PC screenshot"
    assert body["image_url"] is not None
    assert body["image_url"].startswith("/media/")

    img_resp = client.get(body["image_url"])
    assert img_resp.status_code == 200
    assert img_resp.content == png_bytes

    async def failing_capture() -> tuple[bytes, str]:
        raise MCPBridgeError("mcp timeout")

    monkeypatch.setattr(main, "capture_pc_screenshot", failing_capture)
    fail_resp = client.post("/ask", json={"text": "Show me my PC screen", "source": "phone"})
    assert fail_resp.status_code == 200
    fail_body = fail_resp.json()
    assert fail_body["image_url"] is None
    assert "Couldn't grab the screenshot" in fail_body["speech"]


def test_notifications_queue_endpoints_and_notify_phone_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert client.post("/notifications", json={"title": "  ", "body": "hi"}).status_code == 422

    created = client.post(
        "/notifications",
        json={"title": "Build Done", "body": "All tests passed."},
    )
    assert created.status_code == 200
    n1 = created.json()
    assert n1["title"] == "Build Done"
    assert n1["body"] == "All tests passed."
    assert n1["delivered"] is False

    # Ask returning action="notify_phone" queues a second notification automatically.
    class FakeProc:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            payload = {
                "status": "SUCCESS",
                "structured_output": {
                    "speech": "Sent a test notification.",
                    "subtitle": "Notification queued",
                    "action": "notify_phone",
                    "notification": {
                        "title": "Kova Test",
                        "body": "Notifications are working.",
                    },
                },
            }
            return json.dumps(payload).encode("utf-8"), b""

    async def fake_exec(*args, **kwargs):
        return FakeProc()

    monkeypatch.setattr(llm.shutil, "which", lambda name: "/fake/agy")
    monkeypatch.setattr(llm.asyncio, "create_subprocess_exec", fake_exec)

    ask_resp = client.post("/ask", json={"text": "Send me a test notification", "source": "phone"})
    assert ask_resp.status_code == 200
    assert ask_resp.json() == {
        "speech": "Sent a test notification.",
        "subtitle": "Notification queued",
        "image_url": None,
    }

    pending = client.get("/notifications/pending")
    assert pending.status_code == 200
    items = pending.json()["notifications"]
    assert [(i["title"], i["body"], i["delivered"]) for i in items] == [
        ("Build Done", "All tests passed.", False),
        ("Kova Test", "Notifications are working.", False),
    ]

    ack_ok = client.post(f"/notifications/{items[0]['id']}/ack")
    assert ack_ok.status_code == 200
    assert ack_ok.json() == {"status": "ok", "id": items[0]["id"]}

    assert client.post("/notifications/99999/ack").status_code == 404

    pending_after = client.get("/notifications/pending").json()["notifications"]
    assert [i["title"] for i in pending_after] == ["Kova Test"]
