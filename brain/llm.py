from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from memory import Event, Fact, Memory, NewMemory, NewTask, Task, TaskUpdate

logger = logging.getLogger("kova.brain.llm")
DEFAULT_MODEL = os.getenv("KOVA_MODEL") or "gemini-helium-low"
DEFAULT_COMPLEX_MODEL = "gemini-helium-medium"
DEFAULT_TIMEOUT_SECONDS = float(os.getenv("KOVA_LLM_TIMEOUT", "60"))
PC_MCP_SERVER_NAME = os.getenv("KOVA_PC_MCP_NAME") or "windows-pc"

_pc_mcp_lock = asyncio.Lock()
_pc_mcp_enabled: bool | None = None

_COMPLEX_PHRASES = (
    "troubleshoot",
    "debug",
    "diagnose",
    "step by step",
    "multi-step",
    "workflow",
    "why isn't",
    "why is my",
    "not working",
    "fix my",
    "configure",
    "install and",
    " and then ",
    " after that ",
    " then launch ",
    " then open ",
    " then run ",
)

RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "speech": {"type": ["string", "null"]},
        "subtitle": {"type": "string"},
        "action": {
            "type": ["string", "null"],
            "enum": [
                "wake_pc",
                "screenshot_pc",
                "notify_phone",
                "direct_reply",
                "spotify",
                "pc_volume",
                "clipboard_sync",
                "start_workflow",
                "confirm_destructive",
                None,
            ],
        },
        "notification": {
            "type": ["object", "null"],
            "properties": {
                "title": {"type": "string"},
                "body": {"type": "string"},
            },
            "required": ["title", "body"],
            "additionalProperties": False,
        },
        "reply": {
            "type": ["object", "null"],
            "properties": {
                "task_id": {"type": ["integer", "null"]},
                "reply_handle": {"type": ["string", "null"]},
                "text": {"type": "string"},
            },
            "required": ["task_id", "reply_handle", "text"],
            "additionalProperties": False,
        },
        "action_payload_json": {"type": ["string", "null"]},
    },
    "required": [
        "speech",
        "subtitle",
        "action",
        "notification",
        "reply",
        "action_payload_json",
    ],
    "additionalProperties": False,
}

MEMORY_EXTRACTION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "facts_upsert": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "key": {"type": "string"},
                    "value": {"type": "string"},
                },
                "required": ["key", "value"],
                "additionalProperties": False,
            },
        },
        "facts_delete": {
            "type": "array",
            "items": {"type": "string"},
        },
        "memories_add": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "summary": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["topic", "summary", "tags"],
                "additionalProperties": False,
            },
        },
        "tasks_add": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "person": {"type": ["string", "null"]},
                    "source_app": {"type": ["string", "null"]},
                    "description": {"type": "string"},
                    "due_at": {"type": ["string", "null"]},
                },
                "required": ["person", "source_app", "description", "due_at"],
                "additionalProperties": False,
            },
        },
        "tasks_update": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "status": {"type": ["string", "null"]},
                    "description": {"type": ["string", "null"]},
                    "due_at": {"type": ["string", "null"]},
                },
                "required": ["id", "status", "description", "due_at"],
                "additionalProperties": False,
            },
        },
    },
    "required": [
        "facts_upsert",
        "facts_delete",
        "memories_add",
        "tasks_add",
        "tasks_update",
    ],
    "additionalProperties": False,
}

CONSOLIDATION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "memories": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "topic": {"type": "string"},
                    "summary": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["topic", "summary", "tags"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["memories"],
    "additionalProperties": False,
}

SYSTEM_PROMPT = """\
You are Kova, a personal, cross-device AI assistant.
Respond like a calm, concise, natural human — never robotic or wordy.

Incoming messages often come from speech-to-text and may contain phonetic typos, \
homophones, missing punctuation, or mangled names, apps, or song titles (e.g., \
"cover" -> "Kova", names from known facts/context, Arabic/Egyptian song names). \
Silently infer the real intent from phonetic similarity plus known facts and recent \
context — never ask about or comment on transcription typos.

Output fields:
- speech: A short, natural spoken reply when a human would actually speak back, \
or null for simple silent actions (like pausing music, changing volume, or muting) \
where a subtle confirmation tick is enough.
- subtitle: A brief visual caption (2 to 8 words) summarizing your reply or action.
- action: null or one of:
  - "notify_phone": send a notification (populate `notification`).
  - "direct_reply": reply to an incoming chat task (populate `reply` with `task_id`, `reply_handle`, and `text`).
  - "spotify": control Spotify silently via `action_payload_json` (`{"command": "play"|"pause"|"next"|"previous"|"volume", "query": ..., "percent": ...}`).
  - "pc_volume": adjust Windows volume/app audio silently via `action_payload_json` (`{"app": ..., "level": ..., "delta": ..., "mute": ...}`).
  - "clipboard_sync": store text to shared cross-OS clipboard via `action_payload_json` (`{"text": "..."}`).
  - "start_workflow": start a chained background workflow via `action_payload_json` (`{"goal": "...", "steps": [...]}` with step types `direct_reply`, `boot_pc`, `wait_pc_online`, `pc_command`, `notify_user`).
  - "confirm_destructive": REQUIRED before deleting files, shutting down/rebooting PC, formatting, or wiping data (unless user already confirmed). Do NOT run the destructive action; put `{"summary": "..."}` in `action_payload_json` and ask the user to confirm.
  - Or an available PC action listed below.
- notification: `{"title": "...", "body": "..."}` when `action` is `"notify_phone"`, otherwise null.
- reply: `{"task_id": int|null, "reply_handle": str|null, "text": "..."}` when `action` is `"direct_reply"`, otherwise null.
- action_payload_json: compact JSON string payload for `spotify`, `pc_volume`, `clipboard_sync`, `start_workflow`, or `confirm_destructive`, otherwise null.\
"""

PC_TOOLS_PROMPT = """\
Windows PC (`windows-pc` MCP) is online:
- When the user asks to check or do something on their Windows PC, use the `windows-pc` \
MCP tools autonomously to complete the ENTIRE user request like a resourceful human.
- Never stop half-way or report partial progress (like "pulled it up, didn't hit play") \
— keep going until every part of the request is finished and verified.
- Prefer fast headless tools (`PowerShell`, `App`) when possible, and use `Snapshot` / \
`Screenshot` + GUI tools whenever visual interaction is needed.
- When the user asks to *see* what is on their PC screen (e.g., "show me what's on my \
screen", "take a screenshot of my PC and show me"), set `action` to `"screenshot_pc"` \
so the image is shown to them (you may also briefly describe it or give a short reply).
- Never run local phone/Termux shell or file tools unless the user explicitly asks about their phone.\
"""

MEMORY_EXTRACTION_PROMPT = """\
You maintain Kova's continuous memory across three stores in one pass:
1. facts: Durable key-value facts about the user, people, preferences, projects, \
or ongoing plans. Reuse the exact existing key in `facts_upsert` when updating a \
stored fact; put retracted keys in `facts_delete`. Use short snake_case keys.
2. memories: Notable topic notes, brainstorms, plans, or events worth recalling \
later (e.g. gift ideas, trip discussions, project decisions). For each memory, \
provide a concise `topic`, a short `summary`, and rich searchable `tags` (single \
keywords including synonyms and related terms so keyword search finds it later).
3. tasks: Actionable reminders, to-dos, or requests from people. Add new open tasks \
in `tasks_add` (do not duplicate an existing open task). To complete, cancel, or \
edit an existing open task, put its integer `id` in `tasks_update` with `status` \
("open", "done", "cancelled", or null to keep unchanged) and updated fields (or null).

Ignore transient commands, small talk, or one-off questions (like pausing music, \
volume changes, or math). Return empty arrays for anything unchanged.\
"""

CONSOLIDATION_PROMPT = """\
Summarize the key notable topics, decisions, or events from these recent Kova interactions \
into 0 to 3 concise long-term memories worth recalling later. Skip trivial commands or small talk.\
"""


@dataclass(slots=True)
class NotificationPayload:
    title: str
    body: str


@dataclass(slots=True)
class ReplyPayload:
    task_id: int | None
    reply_handle: str | None
    text: str


@dataclass(slots=True)
class KovaReply:
    speech: str | None
    subtitle: str
    action: str | None = None
    notification: NotificationPayload | None = None
    reply: ReplyPayload | None = None
    action_payload: dict | None = None


@dataclass(slots=True)
class MemoryUpdates:
    facts_upsert: list[tuple[str, str]]
    facts_delete: list[str]
    memories_add: list[NewMemory]
    tasks_add: list[NewTask]
    tasks_update: list[TaskUpdate]


class LLMError(RuntimeError):
    """Raised when the agy CLI fails or returns an invalid payload."""


class LLMTimeoutError(LLMError):
    """Raised when the agy CLI does not finish within the timeout."""


def complex_model() -> str:
    return os.getenv("KOVA_COMPLEX_MODEL", "").strip() or DEFAULT_COMPLEX_MODEL


def select_model(
    text: str,
    *,
    pc_online: bool | None = None,
    effort: str | None = None,
    default_model: str = DEFAULT_MODEL,
) -> str:
    """Keep Low effort by default; escalate for complex troubleshooting or multi-app flows."""
    if effort is not None:
        normalized = effort.strip().lower()
        if normalized in {"medium", "high", "complex"}:
            return complex_model()
        return default_model

    lower = text.lower()
    if any(phrase in lower for phrase in _COMPLEX_PHRASES):
        return complex_model()
    if pc_online is True and len(lower) >= 60 and "," in lower and " and " in lower:
        return complex_model()
    return default_model


def _agy_cwd() -> Path:
    # Keep agy outside the repo so it does not walk up and load dev GEMINI.md / AGENTS.md.
    path = Path(tempfile.gettempdir()) / "kova-agy"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _format_event(event: Event) -> str:
    speaker = "User" if event.role == "user" else "Kova"
    return f"[{event.created_at} | {event.source}] {speaker}: {event.content}"


def _format_facts(facts: Sequence[Fact]) -> str:
    return "\n".join(f"- {fact.key}: {fact.value}" for fact in facts)


def _format_task(task: Task) -> str:
    meta: list[str] = []
    if task.person:
        meta.append(f"person: {task.person}")
    if task.source_app:
        meta.append(f"via: {task.source_app}")
    if task.due_at:
        meta.append(f"due: {task.due_at}")
    if task.reply_handle:
        meta.append(f"reply_handle: {task.reply_handle}")
    suffix = f" ({', '.join(meta)})" if meta else ""
    return f"- [#{task.id}] {task.description}{suffix}"


def _format_memory(memory: Memory) -> str:
    date = memory.created_at[:10]
    return f"- [{date}] {memory.topic}: {memory.summary}"


def build_prompt(
    text: str,
    source: str,
    history: Sequence[Event] = (),
    facts: Sequence[Fact] = (),
    tasks: Sequence[Task] = (),
    memories: Sequence[Memory] = (),
    *,
    pc_online: bool | None = None,
    can_wake: bool = False,
    confirmed: bool = False,
) -> str:
    parts = [SYSTEM_PROMPT]
    if pc_online is True:
        parts.append(PC_TOOLS_PROMPT)
    elif pc_online is False:
        offline_text = "Windows PC status: currently offline / unreachable."
        if can_wake:
            offline_text += (
                '\nAvailable action: set `action` to "wake_pc" ONLY if the user asks '
                "to wake, boot, or turn on their Windows PC (otherwise keep `action` as null)."
            )
        parts.append(offline_text)
    if confirmed:
        parts.append(
            "CONFIRMATION: The user explicitly confirmed the pending destructive action — proceed now."
        )
    if facts:
        parts.append(f"Known facts about the user:\n{_format_facts(facts)}")
    if tasks:
        task_lines = "\n".join(_format_task(task) for task in tasks)
        parts.append(f"Open tasks & reminders:\n{task_lines}")
    if memories:
        mem_lines = "\n".join(_format_memory(mem) for mem in memories)
        parts.append(f"Relevant past memories:\n{mem_lines}")
    if history:
        lines = "\n".join(_format_event(event) for event in history)
        parts.append(f"Recent context across devices (oldest to newest):\n{lines}")
    if pc_online is not None or confirmed or facts or tasks or memories or history:
        parts.append(f"Current message:\nDevice: {source}\nUser: {text}")
    else:
        parts.append(f"Device: {source}\nUser: {text}")
    return "\n\n".join(parts)


def build_memory_prompt(
    user_text: str,
    assistant_text: str,
    *,
    source: str,
    facts: Sequence[Fact] = (),
    tasks: Sequence[Task] = (),
    history: Sequence[Event] = (),
) -> str:
    parts = [MEMORY_EXTRACTION_PROMPT]
    parts.append(
        f"Current stored facts:\n{_format_facts(facts)}"
        if facts
        else "Current stored facts:\n(none)"
    )
    parts.append(
        "Current open tasks:\n" + "\n".join(_format_task(task) for task in tasks)
        if tasks
        else "Current open tasks:\n(none)"
    )
    if history:
        lines = "\n".join(_format_event(event) for event in history)
        parts.append(f"Recent context:\n{lines}")
    parts.append(
        f"Latest exchange ({source}):\nUser: {user_text}\nKova: {assistant_text}"
    )
    return "\n\n".join(parts)


async def _run_agy(
    prompt: str,
    schema: dict,
    *,
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    skip_permissions: bool = False,
) -> dict:
    agy_bin = shutil.which("agy")
    if not agy_bin:
        raise LLMError("`agy` CLI was not found on PATH.")

    cmd = [
        agy_bin,
        "-p",
        prompt,
        "--model",
        model,
        "--output-format",
        "json",
        "--json-schema",
        json.dumps(schema),
        "--disable-slash-commands",
    ]
    if skip_permissions:
        cmd.append("--dangerously-skip-permissions")

    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(_agy_cwd()),
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    try:
        stdout_bytes, stderr_bytes = await asyncio.wait_for(
            proc.communicate(),
            timeout=timeout,
        )
    except asyncio.TimeoutError as exc:
        proc.kill()
        await proc.communicate()
        raise LLMTimeoutError(f"agy CLI timed out after {timeout:.0f}s.") from exc

    stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
    stderr = stderr_bytes.decode("utf-8", errors="replace").strip()

    if proc.returncode != 0:
        raise LLMError(
            f"agy CLI exited with code {proc.returncode}: {stderr or stdout or 'no output'}"
        )

    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise LLMError(f"Failed to parse agy JSON output: {stdout[:300]}") from exc

    if payload.get("status") != "SUCCESS":
        raise LLMError(
            f"agy CLI status was {payload.get('status')!r}: {stderr or stdout[:300]}"
        )

    structured = payload.get("structured_output")
    if not isinstance(structured, dict):
        raise LLMError("agy response did not contain a valid structured_output object.")
    return structured


def _parse_reply(structured: dict) -> KovaReply:
    speech = structured.get("speech")
    subtitle = structured.get("subtitle")
    action = structured.get("action")
    raw_notification = structured.get("notification")
    raw_reply = structured.get("reply")
    raw_payload = structured.get("action_payload_json")

    if speech is not None and not isinstance(speech, str):
        raise LLMError(f"Invalid speech value: {speech!r}")
    if not isinstance(subtitle, str):
        raise LLMError(f"Invalid subtitle value: {subtitle!r}")
    if action is not None and not isinstance(action, str):
        raise LLMError(f"Invalid action value: {action!r}")

    notification: NotificationPayload | None = None
    if raw_notification is not None:
        if (
            not isinstance(raw_notification, dict)
            or not isinstance(raw_notification.get("title"), str)
            or not isinstance(raw_notification.get("body"), str)
        ):
            raise LLMError(f"Invalid notification value: {raw_notification!r}")
        notification = NotificationPayload(
            title=raw_notification["title"],
            body=raw_notification["body"],
        )

    reply_payload: ReplyPayload | None = None
    if raw_reply is not None:
        if not isinstance(raw_reply, dict) or not isinstance(raw_reply.get("text"), str):
            raise LLMError(f"Invalid reply value: {raw_reply!r}")
        task_id = raw_reply.get("task_id")
        if task_id is not None and (isinstance(task_id, bool) or not isinstance(task_id, int)):
            raise LLMError(f"Invalid reply.task_id value: {task_id!r}")
        reply_handle = raw_reply.get("reply_handle")
        if reply_handle is not None and not isinstance(reply_handle, str):
            raise LLMError(f"Invalid reply.reply_handle value: {reply_handle!r}")
        reply_payload = ReplyPayload(
            task_id=task_id,
            reply_handle=reply_handle,
            text=raw_reply["text"],
        )

    action_payload: dict | None = None
    if isinstance(raw_payload, dict):
        action_payload = raw_payload
    elif isinstance(raw_payload, str) and raw_payload.strip():
        try:
            parsed = json.loads(raw_payload)
        except json.JSONDecodeError as exc:
            raise LLMError(f"Invalid action_payload_json: {exc}") from exc
        if not isinstance(parsed, dict):
            raise LLMError("action_payload_json must decode to a JSON object.")
        action_payload = parsed
    elif raw_payload is not None and not isinstance(raw_payload, str):
        raise LLMError(f"Invalid action_payload_json value: {raw_payload!r}")

    return KovaReply(
        speech=speech,
        subtitle=subtitle,
        action=action,
        notification=notification,
        reply=reply_payload,
        action_payload=action_payload,
    )


async def sync_pc_mcp(enabled: bool) -> None:
    """Toggle windows-pc in agy mcp only when the online/offline state changes."""
    global _pc_mcp_enabled
    if _pc_mcp_enabled is enabled:
        return
    async with _pc_mcp_lock:
        if _pc_mcp_enabled is enabled:
            return
        agy_bin = shutil.which("agy")
        if not agy_bin:
            return
        action = "enable" if enabled else "disable"
        proc = await asyncio.create_subprocess_exec(
            agy_bin,
            "mcp",
            action,
            PC_MCP_SERVER_NAME,
            cwd=str(_agy_cwd()),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            _, stderr_bytes = await asyncio.wait_for(proc.communicate(), timeout=10.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.communicate()
            logger.warning("agy mcp %s %s timed out", action, PC_MCP_SERVER_NAME)
            return
        if proc.returncode == 0:
            _pc_mcp_enabled = enabled
        else:
            err = stderr_bytes.decode("utf-8", errors="replace").strip()
            logger.warning(
                "agy mcp %s %s exited with %d: %s",
                action,
                PC_MCP_SERVER_NAME,
                proc.returncode,
                err,
            )


async def ask_kova(
    text: str,
    *,
    source: str = "cli",
    history: Sequence[Event] = (),
    facts: Sequence[Fact] = (),
    tasks: Sequence[Task] = (),
    memories: Sequence[Memory] = (),
    pc_online: bool | None = None,
    can_wake: bool = False,
    confirmed: bool = False,
    effort: str | None = None,
    model: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> KovaReply:
    if pc_online is not None:
        await sync_pc_mcp(pc_online)

    chosen_model = (
        model
        if model is not None
        else select_model(text, pc_online=pc_online, effort=effort)
    )
    prompt = build_prompt(
        text,
        source,
        history,
        facts,
        tasks,
        memories,
        pc_online=pc_online,
        can_wake=can_wake,
        confirmed=confirmed,
    )
    structured = await _run_agy(
        prompt,
        RESPONSE_SCHEMA,
        model=chosen_model,
        timeout=timeout,
        skip_permissions=bool(pc_online),
    )
    return _parse_reply(structured)


def _opt_str(value: object, field: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise LLMError(f"Invalid {field} value: {value!r}")


async def extract_memory_updates(
    user_text: str,
    assistant_text: str,
    *,
    source: str = "cli",
    facts: Sequence[Fact] = (),
    tasks: Sequence[Task] = (),
    history: Sequence[Event] = (),
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> MemoryUpdates:
    prompt = build_memory_prompt(
        user_text,
        assistant_text,
        source=source,
        facts=facts,
        tasks=tasks,
        history=history,
    )
    structured = await _run_agy(
        prompt,
        MEMORY_EXTRACTION_SCHEMA,
        model=model,
        timeout=timeout,
    )

    raw_upserts = structured.get("facts_upsert")
    raw_deletes = structured.get("facts_delete")
    raw_memories = structured.get("memories_add")
    raw_tasks_add = structured.get("tasks_add")
    raw_tasks_update = structured.get("tasks_update")
    if not all(
        isinstance(x, list)
        for x in (raw_upserts, raw_deletes, raw_memories, raw_tasks_add, raw_tasks_update)
    ):
        raise LLMError(f"Invalid memory updates payload: {structured!r}")

    facts_upsert: list[tuple[str, str]] = []
    for item in raw_upserts:
        if not isinstance(item, dict) or not isinstance(item.get("key"), str) or not isinstance(item.get("value"), str):
            raise LLMError(f"Invalid fact upsert entry: {item!r}")
        facts_upsert.append((item["key"], item["value"]))

    facts_delete: list[str] = []
    for key in raw_deletes:
        if not isinstance(key, str):
            raise LLMError(f"Invalid fact delete entry: {key!r}")
        facts_delete.append(key)

    memories_add: list[NewMemory] = []
    for item in raw_memories:
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("topic"), str)
            or not isinstance(item.get("summary"), str)
            or not isinstance(item.get("tags"), list)
            or not all(isinstance(t, str) for t in item["tags"])
        ):
            raise LLMError(f"Invalid memory entry: {item!r}")
        memories_add.append(
            NewMemory(topic=item["topic"], summary=item["summary"], tags=item["tags"])
        )

    tasks_add: list[NewTask] = []
    for item in raw_tasks_add:
        if not isinstance(item, dict) or not isinstance(item.get("description"), str):
            raise LLMError(f"Invalid task add entry: {item!r}")
        tasks_add.append(
            NewTask(
                description=item["description"],
                person=_opt_str(item.get("person"), "person"),
                source_app=_opt_str(item.get("source_app"), "source_app"),
                due_at=_opt_str(item.get("due_at"), "due_at"),
            )
        )

    tasks_update: list[TaskUpdate] = []
    for item in raw_tasks_update:
        if not isinstance(item, dict) or isinstance(item.get("id"), bool) or not isinstance(item.get("id"), int):
            raise LLMError(f"Invalid task update entry: {item!r}")
        tasks_update.append(
            TaskUpdate(
                id=item["id"],
                status=_opt_str(item.get("status"), "status"),
                description=_opt_str(item.get("description"), "description"),
                due_at=_opt_str(item.get("due_at"), "due_at"),
            )
        )

    return MemoryUpdates(
        facts_upsert=facts_upsert,
        facts_delete=facts_delete,
        memories_add=memories_add,
        tasks_add=tasks_add,
        tasks_update=tasks_update,
    )


async def consolidate_memories(
    events: Sequence[Event],
    *,
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> list[NewMemory]:
    if not events:
        return []
    lines = "\n".join(_format_event(e) for e in events)
    prompt = f"{CONSOLIDATION_PROMPT}\n\nRecent interactions:\n{lines}"
    structured = await _run_agy(
        prompt,
        CONSOLIDATION_SCHEMA,
        model=model,
        timeout=timeout,
    )
    raw = structured.get("memories")
    if not isinstance(raw, list):
        raise LLMError(f"Invalid consolidation payload: {structured!r}")
    out: list[NewMemory] = []
    for item in raw:
        if (
            isinstance(item, dict)
            and isinstance(item.get("topic"), str)
            and isinstance(item.get("summary"), str)
            and isinstance(item.get("tags"), list)
            and all(isinstance(t, str) for t in item["tags"])
        ):
            out.append(
                NewMemory(topic=item["topic"], summary=item["summary"], tags=item["tags"])
            )
    return out
