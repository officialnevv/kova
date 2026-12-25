from __future__ import annotations

import asyncio
import itertools
import logging
import mimetypes
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path

import edge_tts
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, field_validator

from devices.mcp_bridge import (
    MCPBridgeError,
    capture_pc_screenshot,
    is_pc_online,
    pc_mcp_url,
)
from devices.wol import WoLError, pc_mac, send_wake_on_lan
from llm import DEFAULT_MODEL, LLMError, LLMTimeoutError, ask_kova, extract_memory_updates
from memory import (
    DEFAULT_DB_PATH,
    Event,
    ack_notification,
    add_notification,
    apply_memory_updates,
    list_facts,
    list_pending_notifications,
    list_tasks,
    recent_events,
    record_exchange,
    search_memories,
)

logger = logging.getLogger("kova.brain")
app = FastAPI(title="Kova Brain", version="0.1.0")
DB_PATH = DEFAULT_DB_PATH
DEFAULT_TTS_VOICE = os.getenv("KOVA_TTS_VOICE") or "en-US-AndrewNeural"
DEFAULT_TTS_RATE = os.getenv("KOVA_TTS_RATE") or "+5%"
DEFAULT_MEDIA_DIR = Path(__file__).resolve().parent / "data" / "media"
MAX_MEDIA_FILES = 10
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_media_seq = itertools.count(1)
_memory_lock = asyncio.Lock()


def _media_dir() -> Path:
    return Path(os.getenv("KOVA_MEDIA_DIR") or DEFAULT_MEDIA_DIR)


def _save_media(data: bytes, ext: str, *, max_files: int = MAX_MEDIA_FILES) -> str:
    media_dir = _media_dir()
    media_dir.mkdir(parents=True, exist_ok=True)
    safe_ext = "jpg" if ext.lower() in {"jpg", "jpeg"} else "png"
    filename = f"shot_{time.time_ns()}_{next(_media_seq):04d}.{safe_ext}"
    (media_dir / filename).write_bytes(data)

    files = [p for p in media_dir.iterdir() if p.is_file()]
    if len(files) > max_files:
        files.sort(key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)
        for stale in files[max_files:]:
            try:
                stale.unlink()
            except OSError:
                pass

    return filename


class AskRequest(BaseModel):
    text: str
    source: str = "cli"

    @field_validator("text")
    @classmethod
    def text_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text must not be empty")
        return cleaned


class AskResponse(BaseModel):
    speech: str | None
    subtitle: str
    image_url: str | None = None


class TTSRequest(BaseModel):
    text: str

    @field_validator("text")
    @classmethod
    def text_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("text must not be empty")
        return cleaned


class NotificationCreateRequest(BaseModel):
    title: str
    body: str

    @field_validator("title", "body")
    @classmethod
    def field_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("field must not be empty")
        return cleaned


class NotificationResponse(BaseModel):
    id: int
    title: str
    body: str
    created_at: str
    delivered: bool


class PendingNotificationsResponse(BaseModel):
    notifications: list[NotificationResponse]


async def _update_memory_background(
    user_text: str,
    assistant_text: str,
    *,
    source: str,
    history: Sequence[Event],
    db_path: Path,
) -> None:
    # Serialize memory passes so rapid back-to-back turns see prior updates in order.
    async with _memory_lock:
        try:
            current_facts = list_facts(db_path=db_path)
            open_tasks = list_tasks(status="open", db_path=db_path)
            updates = await extract_memory_updates(
                user_text,
                assistant_text,
                source=source,
                facts=current_facts,
                tasks=open_tasks,
                history=history,
            )
            apply_memory_updates(
                fact_upserts=updates.facts_upsert,
                fact_deletes=updates.facts_delete,
                memories_add=updates.memories_add,
                tasks_add=updates.tasks_add,
                tasks_update=updates.tasks_update,
                db_path=db_path,
            )
        except Exception as exc:
            logger.warning("Background memory pass failed: %s", exc)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "model": DEFAULT_MODEL}


@app.post("/tts")
async def tts(request: TTSRequest) -> Response:
    voice = os.getenv("KOVA_TTS_VOICE") or DEFAULT_TTS_VOICE
    rate = os.getenv("KOVA_TTS_RATE") or DEFAULT_TTS_RATE
    chunks: list[bytes] = []
    try:
        communicate = edge_tts.Communicate(request.text, voice=voice, rate=rate)
        async for chunk in communicate.stream():
            if chunk.get("type") == "audio":
                chunks.append(chunk["data"])
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"TTS synthesis failed: {exc}") from exc

    audio = b"".join(chunks)
    if not audio:
        raise HTTPException(status_code=502, detail="TTS synthesis returned no audio.")
    return Response(content=audio, media_type="audio/mpeg")


@app.get("/media/{filename}")
async def get_media(filename: str) -> FileResponse:
    if filename in {".", ".."} or ".." in filename or not _SAFE_FILENAME_RE.fullmatch(filename):
        raise HTTPException(status_code=400, detail="Invalid filename")

    media_dir = _media_dir().resolve()
    path = (media_dir / filename).resolve()
    if path.parent != media_dir or not path.is_file():
        raise HTTPException(status_code=404, detail="Media not found")

    media_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    return FileResponse(path, media_type=media_type)


@app.post("/notifications", response_model=NotificationResponse)
async def create_notification(request: NotificationCreateRequest) -> NotificationResponse:
    item = add_notification(request.title, request.body, db_path=DB_PATH)
    return NotificationResponse(
        id=item.id,
        title=item.title,
        body=item.body,
        created_at=item.created_at,
        delivered=item.delivered,
    )


@app.get("/notifications/pending", response_model=PendingNotificationsResponse)
async def pending_notifications() -> PendingNotificationsResponse:
    items = list_pending_notifications(db_path=DB_PATH)
    return PendingNotificationsResponse(
        notifications=[
            NotificationResponse(
                id=item.id,
                title=item.title,
                body=item.body,
                created_at=item.created_at,
                delivered=item.delivered,
            )
            for item in items
        ]
    )


@app.post("/notifications/{notification_id}/ack")
async def acknowledge_notification(notification_id: int) -> dict[str, int | str]:
    if not ack_notification(notification_id, db_path=DB_PATH):
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"status": "ok", "id": notification_id}


@app.post("/ask", response_model=AskResponse)
async def ask(request: AskRequest, background_tasks: BackgroundTasks) -> AskResponse:
    history = recent_events(db_path=DB_PATH)
    facts = list_facts(db_path=DB_PATH)
    tasks = list_tasks(status="open", db_path=DB_PATH)
    memories = search_memories(request.text, db_path=DB_PATH)
    pc_online = await is_pc_online() if pc_mcp_url() else None
    can_wake = pc_online is False and pc_mac() is not None

    try:
        reply = await ask_kova(
            request.text,
            source=request.source,
            history=history,
            facts=facts,
            tasks=tasks,
            memories=memories,
            pc_online=pc_online,
            can_wake=can_wake,
        )
    except LLMTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    speech = reply.speech
    subtitle = reply.subtitle
    image_url: str | None = None

    if can_wake and reply.action == "wake_pc":
        try:
            send_wake_on_lan()
        except WoLError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
    elif reply.action == "screenshot_pc" and pc_online is True and pc_mcp_url():
        try:
            img_bytes, ext = await capture_pc_screenshot()
            image_url = f"/media/{_save_media(img_bytes, ext)}"
        except MCPBridgeError as exc:
            logger.warning("PC screenshot capture failed: %s", exc)
            if speech and speech.strip():
                speech = f"{speech.strip()} Couldn't grab the screenshot right now."
            else:
                speech = "I couldn't capture your PC screen right now."
                subtitle = "Screenshot failed"
    elif reply.action == "notify_phone" and reply.notification:
        title = reply.notification.title.strip()
        body = reply.notification.body.strip()
        if title and body:
            add_notification(title, body, db_path=DB_PATH)

    assistant_text = (
        speech.strip()
        if speech and speech.strip()
        else f"[silent: {subtitle}]"
    )
    record_exchange(
        request.text,
        assistant_text,
        source=request.source,
        db_path=DB_PATH,
    )
    background_tasks.add_task(
        _update_memory_background,
        request.text,
        assistant_text,
        source=request.source,
        history=history[-4:],
        db_path=DB_PATH,
    )
    return AskResponse(speech=speech, subtitle=subtitle, image_url=image_url)
