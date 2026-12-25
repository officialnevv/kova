from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from pathlib import Path

from memory import (
    DEFAULT_DB_PATH,
    _clean_optional,
    _connect,
    _utc_now,
    get_task,
    list_tasks,
)


@dataclass(slots=True)
class SocialReply:
    id: int
    reply_handle: str
    person: str | None
    source_app: str | None
    text: str
    status: str
    error: str | None
    created_at: str


def resolve_reply_target(
    *,
    task_id: int | None = None,
    reply_handle: str | None = None,
    person: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> tuple[str, str | None, str | None] | None:
    """Resolve (reply_handle, person, source_app) directly or from open tasks."""
    clean_handle = _clean_optional(reply_handle)
    clean_person = _clean_optional(person)

    if task_id is not None:
        task = get_task(task_id, db_path=db_path)
        if task is not None:
            handle = clean_handle or task.reply_handle
            if handle:
                return handle, clean_person or task.person, task.source_app

    if clean_handle:
        return clean_handle, clean_person, None

    open_tasks = list_tasks(status="open", db_path=db_path)
    replyable = [t for t in open_tasks if t.reply_handle]
    if clean_person:
        needle = clean_person.lower()
        for task in reversed(replyable):
            if task.person and needle in task.person.lower():
                return task.reply_handle, task.person, task.source_app
    if replyable:
        latest = replyable[-1]
        return latest.reply_handle, latest.person, latest.source_app
    return None


def queue_direct_reply(
    reply_handle: str,
    text: str,
    person: str | None = None,
    source_app: str | None = None,
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> SocialReply:
    clean_handle = reply_handle.strip()
    clean_text = text.strip()
    if not clean_handle or not clean_text:
        raise ValueError("reply_handle and text must not be empty")
    clean_person = _clean_optional(person)
    clean_app = _clean_optional(source_app)
    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO social_replies (reply_handle, person, source_app, text, status, error, created_at) "
            "VALUES (?, ?, ?, ?, 'pending', NULL, ?)",
            (clean_handle, clean_person, clean_app, clean_text, now),
        )
        reply_id = int(cursor.lastrowid)
    return SocialReply(
        id=reply_id,
        reply_handle=clean_handle,
        person=clean_person,
        source_app=clean_app,
        text=clean_text,
        status="pending",
        error=None,
        created_at=now,
    )


def list_pending_replies(*, db_path: Path = DEFAULT_DB_PATH) -> list[SocialReply]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, reply_handle, person, source_app, text, status, error, created_at "
            "FROM social_replies WHERE status = 'pending' ORDER BY id ASC"
        ).fetchall()
    return [SocialReply(**dict(row)) for row in rows]


def ack_reply(
    reply_id: int,
    ok: bool,
    error: str | None = None,
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> bool:
    status = "sent" if ok else "failed"
    clean_error = _clean_optional(error)
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "UPDATE social_replies SET status = ?, error = ? WHERE id = ?",
            (status, clean_error, reply_id),
        )
    return cursor.rowcount > 0
