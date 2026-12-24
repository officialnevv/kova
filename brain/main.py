from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel, field_validator

from devices.mcp_bridge import MCPBridge, MCPError, MCPTool
from llm import DEFAULT_MODEL, LLMError, LLMTimeoutError, ask_kova, extract_memory_updates
from memory import (
    DEFAULT_DB_PATH,
    Event,
    apply_memory_updates,
    list_facts,
    list_tasks,
    recent_events,
    record_exchange,
    search_memories,
)

logger = logging.getLogger("kova.brain")
app = FastAPI(title="Kova Brain", version="0.1.0")
DB_PATH = DEFAULT_DB_PATH
PC_BRIDGE = MCPBridge.from_env()
_memory_lock = asyncio.Lock()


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


@app.post("/ask", response_model=AskResponse)
async def ask(request: AskRequest, background_tasks: BackgroundTasks) -> AskResponse:
    history = recent_events(db_path=DB_PATH)
    facts = list_facts(db_path=DB_PATH)
    tasks = list_tasks(status="open", db_path=DB_PATH)
    memories = search_memories(request.text, db_path=DB_PATH)

    tools: list[MCPTool] = []
    pc_status: str | None = None
    if PC_BRIDGE is not None:
        try:
            tools = await PC_BRIDGE.list_tools()
        except MCPError as exc:
            logger.warning("Windows PC MCP unavailable: %s", exc)
            pc_status = "offline"

    try:
        reply = await ask_kova(
            request.text,
            source=request.source,
            history=history,
            facts=facts,
            tasks=tasks,
            memories=memories,
            tools=tools,
            pc_status=pc_status,
            call_tool=PC_BRIDGE.call_tool if tools and PC_BRIDGE is not None else None,
        )
    except LLMTimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except LLMError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    assistant_text = (
        reply.speech.strip()
        if reply.speech and reply.speech.strip()
        else f"[silent: {reply.subtitle}]"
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
    return AskResponse(speech=reply.speech, subtitle=reply.subtitle)
