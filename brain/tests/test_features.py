from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sqlite3
import time

from fastapi.testclient import TestClient
import pytest

from devices import mcp_bridge, pc_control, wol
import llm
from llm import KovaReply, MemoryUpdates, ReplyPayload, build_prompt, select_model
import main
from memory import (
    NewMemory,
    add_task,
    apply_memory_updates,
    create_workflow,
    get_workflow,
    list_facts,
    list_memories,
    list_pending_notifications,
    list_tasks,
    preferred_notification_target,
    record_exchange,
    upsert_presence,
)
from services import scheduler, spotify
from social.reply import list_pending_replies, queue_direct_reply

client = TestClient(main.app)


def _empty_updates() -> MemoryUpdates:
    return MemoryUpdates([], [], [], [], [])


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "brain.db"
    monkeypatch.setattr(main, "DB_PATH", db_path)
    monkeypatch.setattr(main, "_pending_confirmation", None)
    monkeypatch.setattr(llm, "_pc_mcp_enabled", None)
    spotify.clear_token_cache()
    monkeypatch.setenv("KOVA_DISABLE_SCHEDULER", "1")
    monkeypatch.setenv("KOVA_MEDIA_DIR", str(tmp_path / "media"))
    for key in (
        "KOVA_PC_MCP_URL",
        "KOVA_PC_MCP_TOKEN",
        "KOVA_PC_CONTROL_URL",
        "KOVA_PC_MAC",
        "KOVA_PC_BROADCAST",
        "KOVA_COMPLEX_MODEL",
        "SPOTIFY_CLIENT_ID",
        "SPOTIFY_CLIENT_SECRET",
        "SPOTIFY_REFRESH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)

    async def noop_extract(*args, **kwargs) -> MemoryUpdates:
        return _empty_updates()

    monkeypatch.setattr(main, "extract_memory_updates", noop_extract)
    return db_path


# --- 1. Presence & Presence-Aware Notifications ---


def test_presence_routing_active_fullscreen_and_stale(isolated_env: Path) -> None:
    # Default with no presence reports is phone.
    assert preferred_notification_target(db_path=isolated_env) == "phone"

    # Active non-fullscreen PC routes notifications to PC.
    resp = client.post(
        "/presence",
        json={"device": "pc", "active": True, "fullscreen": False, "idle_seconds": 3},
    )
    assert resp.status_code == 200
    assert resp.json() == {"status": "ok", "active_device": "pc"}
    assert preferred_notification_target(db_path=isolated_env) == "pc"

    # Fullscreen game on PC keeps active_device="pc" but routes notifications to phone.
    resp_fs = client.post(
        "/presence",
        json={"device": "pc", "active": True, "fullscreen": True, "idle_seconds": 0},
    )
    assert resp_fs.status_code == 200
    assert resp_fs.json() == {"status": "ok", "active_device": "pc"}
    assert preferred_notification_target(db_path=isolated_env) == "phone"

    # Stale PC presence (>90s) falls back to phone.
    now = datetime(2026, 12, 25, 12, 0, 0, tzinfo=timezone.utc)
    upsert_presence(
        "pc",
        True,
        fullscreen=False,
        now=now - timedelta(seconds=95),
        db_path=isolated_env,
    )
    assert preferred_notification_target(db_path=isolated_env, now=now) == "phone"

    # Fresh PC presence (within 90s) routes to pc.
    upsert_presence(
        "pc",
        True,
        fullscreen=False,
        now=now - timedelta(seconds=30),
        db_path=isolated_env,
    )
    assert preferred_notification_target(db_path=isolated_env, now=now) == "pc"


def test_notifications_target_filtering_and_legacy_migration(tmp_path: Path) -> None:
    # Build a legacy DB without notifications.target or tasks.reminded columns.
    legacy_db = tmp_path / "legacy.db"
    conn = sqlite3.connect(legacy_db)
    conn.executescript(
        """
        CREATE TABLE tasks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            person TEXT, source_app TEXT, description TEXT NOT NULL,
            due_at TEXT, status TEXT NOT NULL DEFAULT 'open',
            reply_handle TEXT, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            title TEXT NOT NULL, body TEXT NOT NULL,
            created_at TEXT NOT NULL, delivered INTEGER NOT NULL DEFAULT 0
        );
        INSERT INTO notifications (title, body, created_at, delivered)
        VALUES ('Legacy Alert', 'Still pending', '2026-12-25T00:00:00Z', 0);
        """
    )
    conn.close()

    # Migration adds target='phone' and preserves existing rows.
    pending_phone = list_pending_notifications(target="phone", db_path=legacy_db)
    assert [(n.title, n.target) for n in pending_phone] == [("Legacy Alert", "phone")]

    # API target filtering: auto resolves to pc when PC is active & not fullscreen.
    client.post("/presence", json={"device": "pc", "active": True, "fullscreen": False})
    r_auto = client.post("/notifications", json={"title": "PC Ping", "body": "At desk"})
    assert r_auto.status_code == 200
    assert r_auto.json()["target"] == "pc"

    r_phone = client.post(
        "/notifications",
        json={"title": "Phone Only", "body": "Pocket alert", "target": "phone"},
    )
    assert r_phone.json()["target"] == "phone"

    r_any = client.post(
        "/notifications",
        json={"title": "Broadcast", "body": "All devices", "target": "any"},
    )
    assert r_any.json()["target"] == "any"

    pc_items = client.get("/notifications/pending?target=pc").json()["notifications"]
    assert [i["title"] for i in pc_items] == ["PC Ping", "Broadcast"]

    # Default query param remains target=phone for backwards compatibility.
    phone_items = client.get("/notifications/pending").json()["notifications"]
    assert [i["title"] for i in phone_items] == ["Phone Only", "Broadcast"]


# --- 2. Social Triage & Direct Reply ---


def test_social_triage_ignores_chatter_and_creates_task_for_actionable(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    responses = iter(
        [
            {
                "actionable": False,
                "description": None,
                "due_at": None,
                "alert_title": None,
                "alert_body": None,
            },
            {
                "actionable": True,
                "description": "Reply to Sami about Rocket League tonight",
                "due_at": "2026-12-25T20:00:00Z",
                "alert_title": "Sami on WhatsApp",
                "alert_body": "Sami asked if you want to play Rocket League tonight.",
            },
        ]
    )

    async def fake_run_agy(prompt: str, schema: dict, *, model: str, **kwargs) -> dict:
        assert model == llm.DEFAULT_MODEL
        return next(responses)

    monkeypatch.setattr(llm, "_run_agy", fake_run_agy)

    # PC is active and not fullscreen, so actionable alert should route to PC.
    client.post("/presence", json={"device": "pc", "active": True, "fullscreen": False})

    r1 = client.post(
        "/social/incoming",
        json={
            "app": "whatsapp",
            "sender": "Group Meme",
            "text": "lmao look at this cat",
            "conversation": "The Boys",
        },
    )
    assert r1.status_code == 200
    assert r1.json() == {"triaged": "ignored", "task_id": None}
    assert list_tasks(db_path=isolated_env) == []
    assert list_pending_notifications(target="pc", db_path=isolated_env) == []

    r2 = client.post(
        "/social/incoming",
        json={
            "app": "whatsapp",
            "sender": "Sami",
            "text": "Hopping on Rocket League at 8?",
            "reply_handle": "wa:sami-42",
        },
    )
    assert r2.status_code == 200
    body = r2.json()
    assert body["triaged"] == "task_created"
    assert isinstance(body["task_id"], int)

    tasks = list_tasks(db_path=isolated_env)
    assert len(tasks) == 1
    assert tasks[0].person == "Sami"
    assert tasks[0].source_app == "whatsapp"
    assert tasks[0].reply_handle == "wa:sami-42"
    assert tasks[0].due_at == "2026-12-25T20:00:00Z"

    pc_alerts = list_pending_notifications(target="pc", db_path=isolated_env)
    assert len(pc_alerts) == 1
    assert pc_alerts[0].title == "Sami on WhatsApp"


def test_direct_reply_queue_ack_and_ask_resolution(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    task = add_task(
        "Reply to Sami about Rocket League",
        person="Sami",
        source_app="whatsapp",
        reply_handle="wa:sami-42",
        db_path=isolated_env,
    )

    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        if "getting on" in text:
            # Resolve via task_id from PC source.
            return KovaReply(
                speech="Told Sami you're getting on.",
                subtitle="Replied to Sami",
                action="direct_reply",
                reply=ReplyPayload(task_id=task.id, reply_handle=None, text="I'm getting on now"),
            )
        # Direct reply_handle from phone source.
        return KovaReply(
            speech="Sent.",
            subtitle="Replied",
            action="direct_reply",
            reply=ReplyPayload(task_id=None, reply_handle="discord:dm-9", text="Sounds good"),
        )

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    assert client.post("/ask", json={"text": "Tell him I'm getting on", "source": "pc"}).status_code == 200
    assert client.post("/ask", json={"text": "Reply sounds good on Discord", "source": "phone"}).status_code == 200

    pending = client.get("/social/replies/pending")
    assert pending.status_code == 200
    replies = pending.json()["replies"]
    assert [(r["reply_handle"], r["text"]) for r in replies] == [
        ("wa:sami-42", "I'm getting on now"),
        ("discord:dm-9", "Sounds good"),
    ]

    ack1 = client.post(f"/social/replies/{replies[0]['id']}/ack", json={"ok": True})
    assert ack1.status_code == 200
    assert ack1.json() == {"status": "ok"}

    ack2 = client.post(
        f"/social/replies/{replies[1]['id']}/ack",
        json={"ok": False, "error": "Notification handle expired"},
    )
    assert ack2.status_code == 200
    assert client.post("/social/replies/99999/ack", json={"ok": True}).status_code == 404
    assert client.get("/social/replies/pending").json() == {"replies": []}


# --- 3. Silent Background Controls, Clipboard & Overview ---


def test_spotify_unconfigured_and_token_caching_play_pause(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    res = spotify.pause()
    assert res["ok"] is False
    assert "not configured" in str(res["error"]).lower()

    monkeypatch.setenv("SPOTIFY_CLIENT_ID", "cid")
    monkeypatch.setenv("SPOTIFY_CLIENT_SECRET", "csec")
    monkeypatch.setenv("SPOTIFY_REFRESH_TOKEN", "rtok")

    calls: list[tuple[str, str, bytes | None]] = []

    class FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *args) -> None:
            return None

        def read(self) -> bytes:
            return self._body

    def fake_urlopen(req, timeout: float):
        calls.append((req.get_method(), req.full_url, req.data))
        if req.full_url == spotify.TOKEN_URL:
            return FakeResp(json.dumps({"access_token": "tok-123", "expires_in": 3600}).encode())
        if "/search?" in req.full_url:
            return FakeResp(
                json.dumps(
                    {"tracks": {"items": [{"uri": "spotify:track:abc", "name": "Tamally Maak"}]}}
                ).encode()
            )
        return FakeResp(b"")

    monkeypatch.setattr(spotify.urllib.request, "urlopen", fake_urlopen)

    play_res = spotify.play("Tamally Maak")
    assert play_res == {
        "ok": True,
        "status": "playing",
        "uri": "spotify:track:abc",
        "track": "Tamally Maak",
    }
    assert spotify.pause() == {"ok": True, "status": "paused"}
    assert spotify.next_track() == {"ok": True, "status": "next"}
    assert spotify.previous_track() == {"ok": True, "status": "previous"}
    assert spotify.set_volume(140) == {"ok": True, "status": "volume_set", "percent": 100}

    # Token endpoint called only ONCE thanks to caching.
    token_calls = [c for c in calls if c[1] == spotify.TOKEN_URL]
    assert len(token_calls) == 1
    play_call = next(c for c in calls if c[1].endswith("/me/player/play"))
    assert json.loads(play_call[2].decode()) == {"uris": ["spotify:track:abc"]}


def test_pc_volume_bridge_and_ask_silent_wiring(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with pytest.raises(pc_control.PCControlError):
        asyncio.run(pc_control.set_pc_volume(level=0.5))

    monkeypatch.setenv("KOVA_PC_CONTROL_URL", "http://100.67.152.18:8766")
    monkeypatch.setenv("KOVA_PC_MCP_TOKEN", "bearer-xyz")

    captured: list[tuple[str, str | None, dict]] = []

    class FakeResp:
        def __enter__(self) -> FakeResp:
            return self

        def __exit__(self, *args) -> None:
            return None

        def read(self) -> bytes:
            return b'{"status":"ok","level":0.3}'

    def fake_urlopen(req, timeout: float):
        captured.append(
            (req.full_url, req.get_header("Authorization"), json.loads(req.data.decode()))
        )
        return FakeResp()

    monkeypatch.setattr(pc_control.urllib.request, "urlopen", fake_urlopen)

    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        return KovaReply(
            speech=None,
            subtitle="Discord volume 30%",
            action="pc_volume",
            action_payload={"app": "discord", "level": 0.3, "delta": None, "mute": None},
        )

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    resp = client.post("/ask", json={"text": "lower discord to 30 percent", "source": "pc"})
    assert resp.status_code == 200
    assert resp.json() == {"speech": None, "subtitle": "Discord volume 30%", "image_url": None}
    assert captured == [
        (
            "http://100.67.152.18:8766/volume",
            "Bearer bearer-xyz",
            {"app": "discord", "level": 0.3, "delta": None, "mute": None},
        )
    ]


def test_clipboard_sync_endpoints_and_overview(isolated_env: Path) -> None:
    assert client.get("/clipboard").json() == {"text": "", "source": "", "updated_at": ""}

    post = client.post("/clipboard", json={"text": "https://example.com/invite", "source": "pc"})
    assert post.status_code == 200
    assert post.json()["text"] == "https://example.com/invite"
    assert post.json()["source"] == "pc"
    assert post.json()["updated_at"].endswith("Z")

    got = client.get("/clipboard").json()
    assert got["text"] == "https://example.com/invite"
    assert got["source"] == "pc"

    # Populate overview data: 2 facts, 2 open tasks, 25 memories (capped at latest 20).
    apply_memory_updates(
        fact_upserts=[("favorite_game", "Rocket League"), ("city", "Cairo")],
        memories_add=[
            NewMemory(f"Topic {i}", f"Summary {i}", ["tag"])
            for i in range(25)
        ],
        db_path=isolated_env,
    )
    add_task("Open task 1", db_path=isolated_env)
    t2 = add_task("Closed task", db_path=isolated_env)
    apply_memory_updates(tasks_update=[llm.TaskUpdate(id=t2.id, status="done")], db_path=isolated_env)

    ov = client.get("/overview")
    assert ov.status_code == 200
    data = ov.json()
    assert len(data["facts"]) == 2
    assert [t["description"] for t in data["tasks"]] == ["Open task 1"]
    assert len(data["memories"]) == 20
    assert data["memories"][0]["topic"] == "Topic 24"


# --- 4. Timed Reminders, Chained Workflows, Daily Consolidation & Tier 5.3 ---


def test_timed_reminders_tick_fires_once_and_ignores_non_iso(isolated_env: Path) -> None:
    now = datetime(2026, 12, 25, 18, 0, 0, tzinfo=timezone.utc)
    add_task(
        "Join Rocket League",
        person="Sami",
        due_at="2026-12-25T17:55:00Z",
        db_path=isolated_env,
    )
    add_task("Future task", due_at="2026-12-25T21:00:00Z", db_path=isolated_env)
    add_task("Loose task", due_at="Friday", db_path=isolated_env)

    fired = asyncio.run(scheduler.tick_reminders(db_path=isolated_env, now=now))
    assert fired == 1

    alerts = list_pending_notifications(target="phone", db_path=isolated_env)
    assert [(a.title, a.body) for a in alerts] == [("Reminder (Sami)", "Join Rocket League")]

    # Second tick does not re-fire.
    assert asyncio.run(scheduler.tick_reminders(db_path=isolated_env, now=now)) == 0


def test_chained_workflow_full_progression_and_timeout(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    task = add_task(
        "Reply to Sami",
        person="Sami",
        source_app="whatsapp",
        reply_handle="wa:sami-42",
        db_path=isolated_env,
    )

    pc_state = {"online": False}
    wol_calls = 0
    pc_commands: list[str] = []

    async def fake_is_pc_online() -> bool:
        return pc_state["online"]

    def fake_wol() -> bytes:
        nonlocal wol_calls
        wol_calls += 1
        return b"\xff" * 102

    async def fake_ask_kova(text: str, **kwargs) -> KovaReply:
        assert kwargs["pc_online"] is True
        pc_commands.append(text)
        return KovaReply(speech="Rocket League launched.", subtitle="Rocket League launched")

    monkeypatch.setattr(mcp_bridge, "is_pc_online", fake_is_pc_online)
    monkeypatch.setattr(wol, "send_wake_on_lan", fake_wol)
    monkeypatch.setattr(llm, "ask_kova", fake_ask_kova)

    wf = create_workflow(
        "Tell Sami I'm getting on, boot PC, launch Rocket League",
        [
            {"type": "direct_reply", "task_id": task.id, "text": "Getting on now!"},
            {"type": "wake_pc"},
            {"type": "wait_pc_online", "timeout_seconds": 120},
            {"type": "pc_command", "command": "Launch Rocket League"},
            {"type": "notify_user", "title": "Ready", "body": "Rocket League is running."},
        ],
        db_path=isolated_env,
    )

    t0 = datetime(2026, 12, 25, 19, 0, 0, tzinfo=timezone.utc)
    # Tick 1: runs direct_reply + wake_pc, then waits on wait_pc_online.
    asyncio.run(scheduler.tick_workflows(db_path=isolated_env, now=t0))
    state1 = get_workflow(wf.id, db_path=isolated_env)
    assert state1 is not None
    assert state1.status == "running"
    assert state1.current_step == 2
    assert wol_calls == 1
    assert [r.text for r in list_pending_replies(db_path=isolated_env)] == ["Getting on now!"]

    # Tick 2: PC comes online -> finishes wait_pc_online -> pc_command -> notify_user -> done!
    pc_state["online"] = True
    asyncio.run(scheduler.tick_workflows(db_path=isolated_env, now=t0 + timedelta(seconds=25)))
    state2 = get_workflow(wf.id, db_path=isolated_env)
    assert state2 is not None
    assert state2.status == "done"
    assert state2.current_step == 5
    assert pc_commands == ["Launch Rocket League"]
    alerts = list_pending_notifications(target="phone", db_path=isolated_env)
    assert [(a.title, a.body) for a in alerts] == [("Ready", "Rocket League is running.")]

    # Separate workflow verifying wait_pc_online timeout marks workflow failed.
    pc_state["online"] = False
    wf_timeout = create_workflow(
        "Wait for offline PC",
        [{"type": "wait_pc_online", "timeout_seconds": 60}],
        db_path=isolated_env,
    )
    asyncio.run(scheduler.tick_workflows(db_path=isolated_env, now=t0))
    assert get_workflow(wf_timeout.id, db_path=isolated_env).status == "running"
    asyncio.run(scheduler.tick_workflows(db_path=isolated_env, now=t0 + timedelta(seconds=65)))
    failed = get_workflow(wf_timeout.id, db_path=isolated_env)
    assert failed is not None
    assert failed.status == "failed"
    assert "did not come online" in failed.context.get("error", "")


def test_daily_memory_consolidation_runs_once_per_day(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    calls = 0

    async def fake_consolidate(events) -> list[NewMemory]:
        nonlocal calls
        calls += 1
        return [
            NewMemory(
                topic="Daily recap",
                summary="Planned Rocket League night with Sami.",
                tags=["sami", "gaming", "rocket"],
            )
        ]

    monkeypatch.setattr(llm, "consolidate_memories", fake_consolidate)

    day1 = datetime(2026, 12, 25, 23, 0, 0, tzinfo=timezone.utc)
    # No events yet -> does not run.
    assert asyncio.run(scheduler.tick_daily_consolidation(db_path=isolated_env, now=day1)) is False
    assert calls == 0

    record_exchange("Playing Rocket League with Sami tonight", "Have fun!", source="phone", db_path=isolated_env)
    assert asyncio.run(scheduler.tick_daily_consolidation(db_path=isolated_env, now=day1)) is True
    assert calls == 1
    assert [m.topic for m in list_memories(db_path=isolated_env)] == ["Daily recap"]

    # Same day -> skipped even if new events arrive.
    record_exchange("Another message", "Sure.", source="pc", db_path=isolated_env)
    assert asyncio.run(scheduler.tick_daily_consolidation(db_path=isolated_env, now=day1)) is False
    assert calls == 1

    # Next day with new events -> runs again.
    day2 = day1 + timedelta(days=1)
    assert asyncio.run(scheduler.tick_daily_consolidation(db_path=isolated_env, now=day2)) is True
    assert calls == 2


def test_dynamic_helium_effort_escalation(monkeypatch: pytest.MonkeyPatch) -> None:
    assert select_model("pause music") == llm.DEFAULT_MODEL
    assert select_model("What is 2 + 2?") == llm.DEFAULT_MODEL
    assert select_model("Troubleshoot why my Wi-Fi keeps disconnecting") == "gemini-helium-medium"
    assert select_model("Open Chrome and then configure the proxy") == "gemini-helium-medium"
    assert select_model("pause music", effort="high") == "gemini-helium-medium"
    assert select_model("troubleshoot audio", effort="low") == llm.DEFAULT_MODEL

    monkeypatch.setenv("KOVA_COMPLEX_MODEL", "gemini-helium-high")
    assert select_model("Debug why my audio driver is not working") == "gemini-helium-high"

    seen_models: list[str] = []

    async def fake_run_agy(prompt: str, schema: dict, *, model: str, **kwargs) -> dict:
        seen_models.append(model)
        return {"speech": "Done.", "subtitle": "Done"}

    monkeypatch.setattr(llm, "_run_agy", fake_run_agy)
    asyncio.run(llm.ask_kova("pause music"))
    asyncio.run(llm.ask_kova("Please troubleshoot my mic settings step by step"))
    assert seen_models == [llm.DEFAULT_MODEL, "gemini-helium-high"]


def test_destructive_action_confirmation_confirm_cancel_and_expire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_calls: list[tuple[str, bool]] = []

    async def fake_ask(text: str, *, source: str = "cli", **kwargs) -> KovaReply:
        confirmed = bool(kwargs.get("confirmed", False))
        seen_calls.append((text, confirmed))
        if "shut down" in text.lower() and not confirmed:
            return KovaReply(
                speech="Are you sure you want to shut down your PC?",
                subtitle="Confirm PC shutdown",
                action="confirm_destructive",
                action_payload={"summary": "Shut down Windows PC"},
            )
        if confirmed:
            return KovaReply(speech="Shutting down your PC now.", subtitle="PC shutting down")
        return KovaReply(speech="Normal reply.", subtitle="OK")

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    # 1) Confirm flow: Turn 1 stores pending confirmation, Turn 2 executes with confirmed=True.
    r1 = client.post("/ask", json={"text": "Shut down my PC", "source": "phone"})
    assert r1.status_code == 200
    assert "Are you sure" in r1.json()["speech"]
    assert main._pending_confirmation is not None

    r2 = client.post("/ask", json={"text": "Yes, do it", "source": "phone"})
    assert r2.status_code == 200
    assert r2.json()["speech"] == "Shutting down your PC now."
    assert seen_calls == [("Shut down my PC", False), ("Shut down my PC", True)]
    assert main._pending_confirmation is None

    # Prompt includes explicit confirmation marker when confirmed=True.
    assert "explicitly confirmed" in build_prompt("Shut down my PC", "phone", confirmed=True)

    # 2) Cancel flow: Turn 2 cancels without invoking LLM.
    seen_calls.clear()
    client.post("/ask", json={"text": "Shut down my PC", "source": "phone"})
    r_cancel = client.post("/ask", json={"text": "Cancel", "source": "phone"})
    assert r_cancel.status_code == 200
    assert r_cancel.json() == {"speech": "Okay, cancelled.", "subtitle": "Action cancelled", "image_url": None}
    assert len(seen_calls) == 1
    assert main._pending_confirmation is None

    # 3) Expiry flow: expired pending confirmation is ignored on "yes".
    seen_calls.clear()
    client.post("/ask", json={"text": "Shut down my PC", "source": "phone"})
    assert main._pending_confirmation is not None
    main._pending_confirmation.expires_at = time.monotonic() - 1.0
    r_exp = client.post("/ask", json={"text": "yes", "source": "phone"})
    assert r_exp.status_code == 200
    assert seen_calls[-1] == ("yes", False)


def test_ask_wires_spotify_clipboard_and_start_workflow(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    spotify_calls: list[dict] = []
    monkeypatch.setattr(
        spotify,
        "dispatch_spotify_action",
        lambda payload: (spotify_calls.append(payload) or {"ok": True, "status": "paused"}),
    )

    replies = iter(
        [
            KovaReply(
                speech=None,
                subtitle="Spotify paused",
                action="spotify",
                action_payload={"command": "pause"},
            ),
            KovaReply(
                speech=None,
                subtitle="Clipboard synced",
                action="clipboard_sync",
                action_payload={"text": "copied snippet"},
            ),
            KovaReply(
                speech="On it — replying to Sami and booting your PC.",
                subtitle="Starting workflow",
                action="start_workflow",
                action_payload={
                    "goal": "Notify user via workflow",
                    "steps": [
                        {"type": "notify_user", "title": "Workflow", "body": "Started OK", "target": "phone"}
                    ],
                },
            ),
        ]
    )

    async def fake_ask(*args, **kwargs) -> KovaReply:
        return next(replies)

    monkeypatch.setattr(main, "ask_kova", fake_ask)

    assert client.post("/ask", json={"text": "pause spotify", "source": "pc"}).status_code == 200
    assert spotify_calls == [{"command": "pause"}]

    assert client.post("/ask", json={"text": "sync clipboard", "source": "pc"}).status_code == 200
    assert client.get("/clipboard").json()["text"] == "copied snippet"

    assert client.post("/ask", json={"text": "start my routine", "source": "phone"}).status_code == 200
    alerts = list_pending_notifications(target="phone", db_path=isolated_env)
    assert [(a.title, a.body) for a in alerts] == [("Workflow", "Started OK")]


def test_lifespan_starts_and_cancels_scheduler_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    started = False
    cancelled = False

    async def fake_loop(db_path_getter, *, interval_seconds: float = 15.0) -> None:
        nonlocal started, cancelled
        started = True
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.delenv("KOVA_DISABLE_SCHEDULER", raising=False)
    monkeypatch.setattr(main, "scheduler_loop", fake_loop)

    with TestClient(main.app) as scoped_client:
        assert scoped_client.get("/health").status_code == 200

    assert started is True
    assert cancelled is True

