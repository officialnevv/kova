from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

from fastapi import BackgroundTasks, FastAPI, HTTPException
from pydantic import BaseModel, field_validator

from llm import DEFAULT_MODEL, LLMError, LLMTimeoutError, ask_kova, extract_facts
from memory import (
    DEFAULT_DB_PATH,
    Event,
    apply_fact_changes,
    list_facts,
    recent_events,
    record_exchange,
)

logger = logging.getLogger("kova.brain")
app = FastAPI(title="Kova Brain", version="0.1.0")
DB_PATH = DEFAULT_DB_PATH
_fact_lock = asyncio.Lock()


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


async def _update_facts_background(
    user_text: str,
    assistant_text: str,
    *,
    source: str,
    history: Sequence[Event],
    db_path: Path,
) -> None:
    # Serialize fact passes so rapid back-to-back turns see prior updates in order.
    async with _fact_lock:
        try:
            current_facts = list_facts(db_path=db_path)
            changes = await extract_facts(
                user_text,
                assistant_text,
                source=source,
                facts=current_facts,
                history=history,
            )
            apply_fact_changes(changes.upsert, changes.delete, db_path=db_path)
        except Exception as exc:
            logger.warning("Background fact extraction failed: %s", exc)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "model": DEFAULT_MODEL}


@app.post("/ask", response_model=AskResponse)
async def ask(request: AskRequest, background_tasks: BackgroundTasks) -> AskResponse:
    history = recent_events(db_path=DB_PATH)
    facts = list_facts(db_path=DB_PATH)
    try:
        reply = await ask_kova(
            request.text,
            source=request.source,
            history=history,
            facts=facts,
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
        _update_facts_background,
        request.text,
        assistant_text,
        source=request.source,
        history=history[-4:],
        db_path=DB_PATH,
    )
    return AskResponse(speech=reply.speech, subtitle=reply.subtitle)
