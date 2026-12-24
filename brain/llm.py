from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from memory import Event, Fact

DEFAULT_MODEL = os.getenv("KOVA_MODEL", "gemini-helium-low")
DEFAULT_TIMEOUT_SECONDS = float(os.getenv("KOVA_LLM_TIMEOUT", "60"))

RESPONSE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "speech": {"type": ["string", "null"]},
        "subtitle": {"type": "string"},
    },
    "required": ["speech", "subtitle"],
    "additionalProperties": False,
}

FACT_EXTRACTION_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "upsert": {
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
        "delete": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["upsert", "delete"],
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

FACT_EXTRACTION_PROMPT = """\
You maintain Kova's durable long-term memory of facts about the user, people, \
preferences, projects, and plans.

Given the current stored facts, brief recent context, and the latest exchange, \
decide if any durable facts should be added, updated, or deleted.

Rules:
- Only store durable facts worth remembering beyond this conversation (people, \
preferences, personal details, projects, ongoing plans, gifts, habits).
- Ignore transient commands, small talk, one-off questions, or ephemeral states \
(like pausing music, volume changes, or math questions).
- If a fact updates or replaces an existing stored fact, reuse its exact existing \
key in `upsert` (do not create a duplicate key).
- If the user retracts or invalidates an existing stored fact, put its exact key \
in `delete`.
- Use short, descriptive snake_case keys (e.g. `sami_birthday_gift`, `user_coffee_preference`).
- If nothing durable changed, return empty arrays for both `upsert` and `delete`.\
"""


@dataclass(slots=True)
class KovaReply:
    speech: str | None
    subtitle: str


@dataclass(slots=True)
class FactChanges:
    upsert: list[tuple[str, str]]
    delete: list[str]


class LLMError(RuntimeError):
    """Raised when the agy CLI fails or returns an invalid payload."""


class LLMTimeoutError(LLMError):
    """Raised when the agy CLI does not finish within the timeout."""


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


def build_prompt(
    text: str,
    source: str,
    history: Sequence[Event] = (),
    facts: Sequence[Fact] = (),
) -> str:
    parts = [SYSTEM_PROMPT]
    if facts:
        parts.append(f"Known facts about the user:\n{_format_facts(facts)}")
    if history:
        lines = "\n".join(_format_event(event) for event in history)
        parts.append(f"Recent context across devices (oldest to newest):\n{lines}")
    if facts or history:
        parts.append(f"Current message:\nDevice: {source}\nUser: {text}")
    else:
        parts.append(f"Device: {source}\nUser: {text}")
    return "\n\n".join(parts)


def build_fact_prompt(
    user_text: str,
    assistant_text: str,
    *,
    source: str,
    facts: Sequence[Fact] = (),
    history: Sequence[Event] = (),
) -> str:
    parts = [FACT_EXTRACTION_PROMPT]
    parts.append(
        f"Current stored facts:\n{_format_facts(facts)}"
        if facts
        else "Current stored facts:\n(none)"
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


async def ask_kova(
    text: str,
    *,
    source: str = "cli",
    history: Sequence[Event] = (),
    facts: Sequence[Fact] = (),
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> KovaReply:
    prompt = build_prompt(text, source, history, facts)
    structured = await _run_agy(prompt, RESPONSE_SCHEMA, model=model, timeout=timeout)

    speech = structured.get("speech")
    subtitle = structured.get("subtitle")
    if speech is not None and not isinstance(speech, str):
        raise LLMError(f"Invalid speech value: {speech!r}")
    if not isinstance(subtitle, str):
        raise LLMError(f"Invalid subtitle value: {subtitle!r}")

    return KovaReply(speech=speech, subtitle=subtitle)


async def extract_facts(
    user_text: str,
    assistant_text: str,
    *,
    source: str = "cli",
    facts: Sequence[Fact] = (),
    history: Sequence[Event] = (),
    model: str = DEFAULT_MODEL,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> FactChanges:
    prompt = build_fact_prompt(
        user_text,
        assistant_text,
        source=source,
        facts=facts,
        history=history,
    )
    structured = await _run_agy(
        prompt,
        FACT_EXTRACTION_SCHEMA,
        model=model,
        timeout=timeout,
    )

    raw_upserts = structured.get("upsert")
    raw_deletes = structured.get("delete")
    if not isinstance(raw_upserts, list) or not isinstance(raw_deletes, list):
        raise LLMError(f"Invalid fact changes payload: {structured!r}")

    upserts: list[tuple[str, str]] = []
    for item in raw_upserts:
        if not isinstance(item, dict):
            raise LLMError(f"Invalid fact upsert entry: {item!r}")
        key = item.get("key")
        value = item.get("value")
        if not isinstance(key, str) or not isinstance(value, str):
            raise LLMError(f"Invalid fact upsert entry: {item!r}")
        upserts.append((key, value))

    deletes: list[str] = []
    for key in raw_deletes:
        if not isinstance(key, str):
            raise LLMError(f"Invalid fact delete entry: {key!r}")
        deletes.append(key)

    return FactChanges(upsert=upserts, delete=deletes)
