from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from devices.mcp_bridge import MCPError, MCPTool, MCPToolResult, format_tools_for_prompt
from memory import Event, Fact, Memory, NewMemory, NewTask, Task, TaskUpdate

DEFAULT_MODEL = os.getenv("KOVA_MODEL") or "gemini-helium-low"
DEFAULT_TOOL_MODEL = os.getenv("KOVA_TOOL_MODEL") or "gemini-helium-medium"
DEFAULT_TIMEOUT_SECONDS = float(os.getenv("KOVA_LLM_TIMEOUT", "60"))
MAX_TOOL_STEPS = 10

RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "speech": {"type": ["string", "null"]},
        "subtitle": {"type": "string"},
    },
    "required": ["speech", "subtitle"],
    "additionalProperties": False,
}

TOOL_RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "speech": {"type": ["string", "null"]},
        "subtitle": {"type": "string"},
        "tool_call": {
            "type": ["object", "null"],
            "properties": {
                "name": {"type": "string"},
                "arguments_json": {"type": "string"},
            },
            "required": ["name", "arguments_json"],
            "additionalProperties": False,
        },
    },
    "required": ["speech", "subtitle", "tool_call"],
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

SYSTEM_PROMPT = """\
You are Kova, a personal, cross-device AI assistant.
Respond like a calm, concise, natural human — never robotic or wordy.

Output fields:
- speech: A short, natural spoken reply when a human would actually speak back, \
or null for simple silent actions (like pausing music, changing volume, or muting) \
where a subtle confirmation tick is enough.
- subtitle: A brief visual caption (2 to 8 words) summarizing your reply or action.\
"""

TOOL_RULES_PROMPT = """\
Tool-use rules:
- Complete the ENTIRE user request autonomously before setting `tool_call` to null. \
Never stop after an intermediate step and never report partial progress (like "I opened X") \
when more of the request remains — keep issuing tool calls until every part is done.
- To run a tool, set `tool_call` to `{"name": "<tool>", "arguments_json": "<JSON object string>"}` \
and leave `speech` as null.
- Prefer fast headless tools (`PowerShell`, `App`, `FileSystem`) over GUI clicks, and combine \
multi-step OS tasks into a single `PowerShell` command when possible.
- Verify the result if needed (or retry on error) before finishing.
- Only after the full request is completed (or if no PC tool is needed), set `tool_call` to null \
and give your final `speech` (or null for simple silent actions like opening an app) and `subtitle`.\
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


@dataclass(slots=True)
class KovaReply:
    speech: str | None
    subtitle: str


@dataclass(slots=True)
class ToolTrace:
    name: str
    arguments: dict
    output: str
    is_error: bool = False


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


ToolCaller = Callable[[str, dict], Awaitable[MCPToolResult]]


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
    suffix = f" ({', '.join(meta)})" if meta else ""
    return f"- [#{task.id}] {task.description}{suffix}"


def _format_memory(memory: Memory) -> str:
    date = memory.created_at[:10]
    return f"- [{date}] {memory.topic}: {memory.summary}"


def _format_tool_trace(trace: Sequence[ToolTrace]) -> str:
    blocks: list[str] = []
    for step in trace:
        status = "ERROR" if step.is_error else "OK"
        args_str = json.dumps(step.arguments)
        blocks.append(f"- {step.name}({args_str}) -> [{status}]\n{step.output}")
    return "\n".join(blocks)


def build_prompt(
    text: str,
    source: str,
    history: Sequence[Event] = (),
    facts: Sequence[Fact] = (),
    tasks: Sequence[Task] = (),
    memories: Sequence[Memory] = (),
    *,
    tools: Sequence[MCPTool] = (),
    pc_status: str | None = None,
    tool_trace: Sequence[ToolTrace] = (),
) -> str:
    parts = [SYSTEM_PROMPT]
    if tools:
        parts.append(f"Windows PC tools (online):\n{format_tools_for_prompt(tools)}\n\n{TOOL_RULES_PROMPT}")
    elif pc_status == "offline":
        parts.append("Windows PC status: currently offline / unreachable.")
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
    if tools or pc_status or facts or tasks or memories or history or tool_trace:
        parts.append(f"Current message:\nDevice: {source}\nUser: {text}")
    else:
        parts.append(f"Device: {source}\nUser: {text}")
    if tool_trace:
        parts.append(f"Tool results from this turn:\n{_format_tool_trace(tool_trace)}")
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
) -> dict:
    agy_bin = shutil.which("agy")
    if not agy_bin:
        raise LLMError("`agy` CLI was not found on PATH.")

    proc = await asyncio.create_subprocess_exec(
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
    if speech is not None and not isinstance(speech, str):
        raise LLMError(f"Invalid speech value: {speech!r}")
    if not isinstance(subtitle, str):
        raise LLMError(f"Invalid subtitle value: {subtitle!r}")
    return KovaReply(speech=speech, subtitle=subtitle)


async def ask_kova(
    text: str,
    *,
    source: str = "cli",
    history: Sequence[Event] = (),
    facts: Sequence[Fact] = (),
    tasks: Sequence[Task] = (),
    memories: Sequence[Memory] = (),
    tools: Sequence[MCPTool] = (),
    pc_status: str | None = None,
    call_tool: ToolCaller | None = None,
    model: str = DEFAULT_MODEL,
    tool_model: str | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> KovaReply:
    if not tools or call_tool is None:
        prompt = build_prompt(
            text, source, history, facts, tasks, memories, pc_status=pc_status
        )
        structured = await _run_agy(prompt, RESPONSE_SCHEMA, model=model, timeout=timeout)
        return _parse_reply(structured)

    available_names = {t.name for t in tools}
    tool_trace: list[ToolTrace] = []
    escalated_model = tool_model or DEFAULT_TOOL_MODEL

    for _ in range(MAX_TOOL_STEPS):
        prompt = build_prompt(
            text,
            source,
            history,
            facts,
            tasks,
            memories,
            tools=tools,
            tool_trace=tool_trace,
        )
        step_model = escalated_model if tool_trace else model
        structured = await _run_agy(
            prompt, TOOL_RESPONSE_SCHEMA, model=step_model, timeout=timeout
        )
        raw_call = structured.get("tool_call")
        if raw_call is None:
            return _parse_reply(structured)

        if not isinstance(raw_call, dict) or not isinstance(raw_call.get("name"), str) or not isinstance(raw_call.get("arguments_json"), str):
            raise LLMError(f"Invalid tool_call payload: {raw_call!r}")

        tool_name = raw_call["name"].strip()
        try:
            args = json.loads(raw_call["arguments_json"] or "{}")
            if not isinstance(args, dict):
                raise ValueError("arguments_json must decode to a JSON object")
        except (json.JSONDecodeError, ValueError) as exc:
            tool_trace.append(
                ToolTrace(tool_name, {}, f"Invalid arguments_json: {exc}", is_error=True)
            )
            continue

        if tool_name not in available_names:
            tool_trace.append(
                ToolTrace(tool_name, args, f"Unknown tool: {tool_name}", is_error=True)
            )
            continue

        try:
            result = await call_tool(tool_name, args)
            tool_trace.append(
                ToolTrace(tool_name, args, result.text, is_error=result.is_error)
            )
        except MCPError as exc:
            tool_trace.append(ToolTrace(tool_name, args, str(exc), is_error=True))

    # Max tool steps reached: force a final spoken/silent reply with collected results.
    final_prompt = build_prompt(
        text,
        source,
        history,
        facts,
        tasks,
        memories,
        tool_trace=tool_trace,
    )
    structured = await _run_agy(
        final_prompt, RESPONSE_SCHEMA, model=escalated_model, timeout=timeout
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
