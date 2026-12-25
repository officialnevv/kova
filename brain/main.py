from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, suppress
from dataclasses import asdict, dataclass
import itertools
import logging
import mimetypes
import os
import re
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

import edge_tts
from fastapi import BackgroundTasks, FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, field_validator

from devices.mcp_bridge import (
    MCPBridgeError,
    capture_pc_screenshot,
    is_pc_online,
    pc_mcp_url,
)
from devices.pc_control import PCControlError, set_pc_volume
from devices.wol import WoLError, pc_mac, send_wake_on_lan
from llm import DEFAULT_MODEL, LLMError, LLMTimeoutError, ask_kova, extract_memory_updates
from memory import (
    DEFAULT_DB_PATH,
    Event,
    ack_notification,
    active_device,
    add_notification,
    apply_memory_updates,
    create_workflow,
    get_clipboard,
    list_facts,
    list_memories,
    list_pending_notifications,
    list_tasks,
    recent_events,
    record_exchange,
    search_memories,
    set_clipboard,
    upsert_presence,
)
from services import spotify
from services.scheduler import scheduler_loop, tick_workflows
from social.reply import (
    ack_reply,
    list_pending_replies,
    queue_direct_reply,
    resolve_reply_target,
)
from social.triage import triage_incoming_message

logger = logging.getLogger("kova.brain")
DB_PATH = DEFAULT_DB_PATH
DEFAULT_TTS_VOICE = os.getenv("KOVA_TTS_VOICE") or "en-US-AndrewNeural"
DEFAULT_TTS_RATE = os.getenv("KOVA_TTS_RATE") or "+5%"
DEFAULT_MEDIA_DIR = Path(__file__).resolve().parent / "data" / "media"
MAX_MEDIA_FILES = 10
CONFIRMATION_TTL_SECONDS = 120.0
_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_CONFIRM_WORDS = frozenset(
    {
        "yes",
        "yeah",
        "yep",
        "yup",
        "do it",
        "confirm",
        "confirmed",
        "go ahead",
        "proceed",
        "sure",
        "ok",
        "okay",
        "yes do it",
        "yes please",
    }
)
_CANCEL_WORDS = frozenset(
    {
        "no",
        "nope",
        "nah",
        "cancel",
        "stop",
        "abort",
        "never mind",
        "nevermind",
        "dont",
        "don't",
        "no cancel",
    }
)
_media_seq = itertools.count(1)
_memory_lock = asyncio.Lock()


@dataclass(slots=True)
class _PendingConfirmation:
    action_summary: str
    original_text: str
    source: str
    expires_at: float


_pending_confirmation: _PendingConfirmation | None = None


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task: asyncio.Task | None = None
    if os.getenv("KOVA_DISABLE_SCHEDULER") != "1":
        task = asyncio.create_task(scheduler_loop(lambda: DB_PATH))
    try:
        yield
    finally:
        if task is not None:
            task.cancel()
            with suppress(asyncio.CancelledError):
                await task


app = FastAPI(title="Kova Brain", version="0.1.0", lifespan=lifespan)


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


def _normalize_confirmation_reply(text: str) -> str:
    cleaned = re.sub(r"[^a-z0-9'\s]+", " ", text.lower())
    return " ".join(cleaned.split())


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


class PresenceRequest(BaseModel):
    device: Literal["pc", "laptop", "phone"]
    active: bool
    fullscreen: bool = False
    idle_seconds: int = 0


class NotificationCreateRequest(BaseModel):
    title: str
    body: str
    target: Literal["auto", "phone", "pc", "any"] = "auto"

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
    target: str
    created_at: str
    delivered: bool


class PendingNotificationsResponse(BaseModel):
    notifications: list[NotificationResponse]


class SocialIncomingRequest(BaseModel):
    app: str
    sender: str
    text: str
    reply_handle: str | None = None
    conversation: str | None = None

    @field_validator("app", "sender", "text")
    @classmethod
    def field_must_not_be_blank(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("field must not be empty")
        return cleaned


class SocialReplyAckRequest(BaseModel):
    ok: bool
    error: str | None = None


class ClipboardUpdateRequest(BaseModel):
    text: str
    source: str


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


@app.post("/presence")
async def report_presence(request: PresenceRequest) -> dict[str, str]:
    upsert_presence(
        request.device,
        request.active,
        fullscreen=request.fullscreen,
        idle_seconds=request.idle_seconds,
        db_path=DB_PATH,
    )
    return {"status": "ok", "active_device": active_device(db_path=DB_PATH)}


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
    item = add_notification(
        request.title,
        request.body,
        target=request.target,
        db_path=DB_PATH,
    )
    return NotificationResponse(
        id=item.id,
        title=item.title,
        body=item.body,
        target=item.target,
        created_at=item.created_at,
        delivered=item.delivered,
    )


@app.get("/notifications/pending", response_model=PendingNotificationsResponse)
async def pending_notifications(
    target: Literal["phone", "pc"] = Query(default="phone"),
) -> PendingNotificationsResponse:
    items = list_pending_notifications(target=target, db_path=DB_PATH)
    return PendingNotificationsResponse(
        notifications=[
            NotificationResponse(
                id=item.id,
                title=item.title,
                body=item.body,
                target=item.target,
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


@app.post("/social/incoming")
async def social_incoming(request: SocialIncomingRequest) -> dict[str, str | int | None]:
    try:
        return await triage_incoming_message(
            request.app,
            request.sender,
            request.text,
            reply_handle=request.reply_handle,
            conversation=request.conversation,
            db_path=DB_PATH,
        )
    except LLMTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.get("/social/replies/pending")
async def pending_social_replies() -> dict[str, list[dict[str, int | str]]]:
    replies = list_pending_replies(db_path=DB_PATH)
    return {
        "replies": [
            {"id": r.id, "reply_handle": r.reply_handle, "text": r.text}
            for r in replies
        ]
    }


@app.post("/social/replies/{reply_id}/ack")
async def acknowledge_social_reply(
    reply_id: int,
    request: SocialReplyAckRequest,
) -> dict[str, str]:
    if not ack_reply(reply_id, request.ok, request.error, db_path=DB_PATH):
        raise HTTPException(status_code=404, detail="Reply not found")
    return {"status": "ok"}


@app.post("/clipboard")
async def update_clipboard(request: ClipboardUpdateRequest) -> dict[str, str]:
    entry = set_clipboard(request.text, request.source, db_path=DB_PATH)
    return asdict(entry)


@app.get("/clipboard")
async def read_clipboard() -> dict[str, str]:
    entry = get_clipboard(db_path=DB_PATH)
    return asdict(entry)


@app.get("/overview")
async def overview() -> dict[str, list[dict]]:
    return {
        "facts": [asdict(f) for f in list_facts(db_path=DB_PATH)],
        "tasks": [asdict(t) for t in list_tasks(status="open", db_path=DB_PATH)],
        "memories": [asdict(m) for m in list_memories(db_path=DB_PATH, limit=20)],
    }


@app.post("/ask", response_model=AskResponse)
async def ask(request: AskRequest, background_tasks: BackgroundTasks) -> AskResponse:
    global _pending_confirmation

    effective_text = request.text
    confirmed = False

    pending = _pending_confirmation
    if pending is not None:
        if time.monotonic() > pending.expires_at:
            _pending_confirmation = None
        else:
            norm = _normalize_confirmation_reply(request.text)
            if norm in _CONFIRM_WORDS:
                _pending_confirmation = None
                effective_text = pending.original_text
                confirmed = True
            elif norm in _CANCEL_WORDS:
                _pending_confirmation = None
                record_exchange(
                    request.text,
                    "Okay, cancelled.",
                    source=request.source,
                    db_path=DB_PATH,
                )
                return AskResponse(speech="Okay, cancelled.", subtitle="Action cancelled")
            else:
                _pending_confirmation = None

    history = recent_events(db_path=DB_PATH)
    facts = list_facts(db_path=DB_PATH)
    tasks = list_tasks(status="open", db_path=DB_PATH)
    memories = search_memories(effective_text, db_path=DB_PATH)
    pc_online = await is_pc_online() if pc_mcp_url() else None
    can_wake = pc_online is False and pc_mac() is not None

    ask_kwargs: dict[str, object] = {
        "source": request.source,
        "history": history,
        "facts": facts,
        "tasks": tasks,
        "memories": memories,
        "pc_online": pc_online,
        "can_wake": can_wake,
    }
    if confirmed:
        ask_kwargs["confirmed"] = True

    try:
        reply = await ask_kova(effective_text, **ask_kwargs)
    except LLMTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    speech = reply.speech
    subtitle = reply.subtitle
    image_url: str | None = None
    payload = reply.action_payload or {}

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
            add_notification(title, body, target="phone", db_path=DB_PATH)
    elif reply.action == "direct_reply" and reply.reply and reply.reply.text.strip():
        resolved = resolve_reply_target(
            task_id=reply.reply.task_id,
            reply_handle=reply.reply.reply_handle,
            db_path=DB_PATH,
        )
        if resolved is not None:
            handle, person, source_app = resolved
            queue_direct_reply(
                handle,
                reply.reply.text,
                person=person,
                source_app=source_app,
                db_path=DB_PATH,
            )
        else:
            speech = "I couldn't find an active chat thread to reply to."
            subtitle = "No reply thread"
    elif reply.action == "spotify" and payload:
        result = await asyncio.to_thread(spotify.dispatch_spotify_action, payload)
        if not result.get("ok"):
            logger.warning("Spotify action failed: %s", result.get("error"))
            if not speech or not speech.strip():
                speech = str(result.get("error") or "Spotify command failed.")
                subtitle = "Spotify unavailable"
    elif reply.action == "pc_volume" and payload:
        try:
            await set_pc_volume(
                app=payload.get("app") if isinstance(payload.get("app"), str) else None,
                level=float(payload["level"]) if payload.get("level") is not None else None,
                delta=float(payload["delta"]) if payload.get("delta") is not None else None,
                mute=bool(payload["mute"]) if payload.get("mute") is not None else None,
            )
        except (PCControlError, TypeError, ValueError) as exc:
            logger.warning("PC volume control failed: %s", exc)
            if not speech or not speech.strip():
                speech = "Couldn't adjust your PC volume right now."
                subtitle = "Volume control failed"
    elif reply.action == "clipboard_sync" and isinstance(payload.get("text"), str):
        set_clipboard(payload["text"], request.source, db_path=DB_PATH)
    elif reply.action == "start_workflow" and isinstance(payload.get("steps"), list):
        steps = [s for s in payload["steps"] if isinstance(s, dict)]
        if steps:
            goal = str(payload.get("goal") or effective_text).strip() or effective_text
            create_workflow(goal, steps, db_path=DB_PATH)
            background_tasks.add_task(tick_workflows, db_path=DB_PATH)
    elif reply.action == "confirm_destructive":
        summary = str(payload.get("summary") or subtitle or effective_text).strip()
        _pending_confirmation = _PendingConfirmation(
            action_summary=summary,
            original_text=effective_text,
            source=request.source,
            expires_at=time.monotonic() + CONFIRMATION_TTL_SECONDS,
        )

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
