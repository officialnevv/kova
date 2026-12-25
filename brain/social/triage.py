from __future__ import annotations

from pathlib import Path

import llm
from memory import DEFAULT_DB_PATH, _utc_now, add_notification, add_task

TRIAGE_SCHEMA: dict = {
    "type": "object",
    "properties": {
        "actionable": {"type": "boolean"},
        "description": {"type": ["string", "null"]},
        "due_at": {"type": ["string", "null"]},
        "alert_title": {"type": ["string", "null"]},
        "alert_body": {"type": ["string", "null"]},
    },
    "required": ["actionable", "description", "due_at", "alert_title", "alert_body"],
    "additionalProperties": False,
}

TRIAGE_PROMPT = """\
You triage incoming chat notifications for Kova.
Decide if the message is truly actionable: a real request from a friend, an invite, \
a direct question needing a reply, or a time-sensitive ask.
Ignore memes, small talk, group chatter, reactions ("lol", "nice", emojis), promos, \
and automated alerts.

If NOT actionable: set actionable=false and all other fields to null.
If actionable:
- description: concise task summary (e.g. "Reply to Sami about Rocket League tonight").
- due_at: ISO 8601 UTC timestamp if a concrete time is mentioned relative to Current UTC, else null.
- alert_title: short notification title (2 to 5 words).
- alert_body: concise 1-sentence notification body.\
"""


def build_triage_prompt(
    app: str,
    sender: str,
    text: str,
    *,
    conversation: str | None = None,
) -> str:
    lines = [
        TRIAGE_PROMPT,
        f"Current UTC: {_utc_now()}",
        f"App: {app}",
        f"Sender: {sender}",
    ]
    if conversation:
        lines.append(f"Conversation: {conversation}")
    lines.append(f"Message: {text}")
    return "\n\n".join(lines)


async def triage_incoming_message(
    app: str,
    sender: str,
    text: str,
    *,
    reply_handle: str | None = None,
    conversation: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
    model: str = llm.DEFAULT_MODEL,
) -> dict[str, str | int | None]:
    prompt = build_triage_prompt(app, sender, text, conversation=conversation)
    result = await llm._run_agy(prompt, TRIAGE_SCHEMA, model=model)

    if not result.get("actionable"):
        return {"triaged": "ignored", "task_id": None}

    raw_desc = result.get("description")
    description = (
        raw_desc.strip()
        if isinstance(raw_desc, str) and raw_desc.strip()
        else f"Reply to {sender}: {text.strip()[:100]}"
    )
    due_at = result.get("due_at") if isinstance(result.get("due_at"), str) else None
    raw_title = result.get("alert_title")
    raw_body = result.get("alert_body")
    alert_title = (
        raw_title.strip()
        if isinstance(raw_title, str) and raw_title.strip()
        else f"{sender} ({app})"
    )
    alert_body = (
        raw_body.strip()
        if isinstance(raw_body, str) and raw_body.strip()
        else description
    )

    task = add_task(
        description,
        person=sender,
        source_app=app,
        due_at=due_at,
        reply_handle=reply_handle,
        db_path=db_path,
    )
    add_notification(alert_title, alert_body, target="auto", db_path=db_path)
    return {"triaged": "task_created", "task_id": task.id}
