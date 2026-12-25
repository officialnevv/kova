from __future__ import annotations

import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(
    os.getenv("KOVA_DB_PATH") or Path(__file__).resolve().parent / "data" / "brain.db"
)
EVENT_LIMIT = 25
MEMORY_SEARCH_LIMIT = 5
VALID_TASK_STATUSES = frozenset({"open", "done", "cancelled"})

_STOPWORDS = frozenset(
    {
        "a", "about", "an", "and", "are", "at", "be", "can", "could", "did",
        "do", "does", "for", "from", "had", "has", "have", "hey", "how", "i",
        "in", "is", "it", "just", "kova", "me", "my", "of", "on", "or",
        "please", "remember", "should", "tell", "that", "the", "this", "to",
        "was", "we", "were", "what", "when", "where", "which", "who", "will",
        "with", "would", "you", "your",
    }
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    source TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS facts (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    topic TEXT NOT NULL,
    summary TEXT NOT NULL,
    tags TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
    topic,
    summary,
    tags,
    content='memories',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
    INSERT INTO memories_fts(rowid, topic, summary, tags)
    VALUES (new.id, new.topic, new.summary, new.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, topic, summary, tags)
    VALUES ('delete', old.id, old.topic, old.summary, old.tags);
END;

CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
    INSERT INTO memories_fts(memories_fts, rowid, topic, summary, tags)
    VALUES ('delete', old.id, old.topic, old.summary, old.tags);
    INSERT INTO memories_fts(rowid, topic, summary, tags)
    VALUES (new.id, new.topic, new.summary, new.tags);
END;

CREATE TABLE IF NOT EXISTS tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    person TEXT,
    source_app TEXT,
    description TEXT NOT NULL,
    due_at TEXT,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'cancelled')),
    reply_handle TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0
);
"""


@dataclass(slots=True)
class Event:
    id: int
    role: str
    source: str
    content: str
    created_at: str


@dataclass(slots=True)
class Fact:
    key: str
    value: str
    updated_at: str


@dataclass(slots=True)
class Memory:
    id: int
    topic: str
    summary: str
    tags: str
    created_at: str


@dataclass(slots=True)
class Task:
    id: int
    person: str | None
    source_app: str | None
    description: str
    due_at: str | None
    status: str
    reply_handle: str | None
    created_at: str
    updated_at: str


@dataclass(slots=True)
class NewMemory:
    topic: str
    summary: str
    tags: list[str]


@dataclass(slots=True)
class NewTask:
    description: str
    person: str | None = None
    source_app: str | None = None
    due_at: str | None = None
    reply_handle: str | None = None


@dataclass(slots=True)
class TaskUpdate:
    id: int
    status: str | None = None
    description: str | None = None
    due_at: str | None = None


@dataclass(slots=True)
class Notification:
    id: int
    title: str
    body: str
    created_at: str
    delivered: bool


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")


def _clean_optional(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    return cleaned or None


def _build_fts_query(text: str) -> str | None:
    seen: set[str] = set()
    terms: list[str] = []
    for token in re.findall(r"[a-z0-9]+", text.lower()):
        if len(token) < 2 or token in _STOPWORDS or token in seen:
            continue
        seen.add(token)
        terms.append(f'"{token}"')
        if len(terms) >= 16:
            break
    return " OR ".join(terms) if terms else None


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_SQL)
    return conn


def recent_events(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    limit: int = EVENT_LIMIT,
) -> list[Event]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, role, source, content, created_at "
            "FROM events ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [Event(**dict(row)) for row in reversed(rows)]


def record_exchange(
    user_text: str,
    assistant_text: str,
    *,
    source: str,
    db_path: Path = DEFAULT_DB_PATH,
    limit: int = EVENT_LIMIT,
) -> None:
    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        conn.executemany(
            "INSERT INTO events (role, source, content, created_at) VALUES (?, ?, ?, ?)",
            [
                ("user", source, user_text, now),
                ("assistant", source, assistant_text, now),
            ],
        )
        # shortcut: hard-prunes beyond limit; revisit if Tier 5 daily consolidation reads directly from events
        conn.execute(
            "DELETE FROM events WHERE id NOT IN "
            "(SELECT id FROM events ORDER BY id DESC LIMIT ?)",
            (limit,),
        )


def list_facts(*, db_path: Path = DEFAULT_DB_PATH) -> list[Fact]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT key, value, updated_at FROM facts ORDER BY key ASC"
        ).fetchall()
    return [Fact(**dict(row)) for row in rows]


def list_memories(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    limit: int = 20,
) -> list[Memory]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, topic, summary, tags, created_at "
            "FROM memories ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [Memory(**dict(row)) for row in rows]


def search_memories(
    query: str,
    *,
    db_path: Path = DEFAULT_DB_PATH,
    limit: int = MEMORY_SEARCH_LIMIT,
) -> list[Memory]:
    fts_query = _build_fts_query(query)
    if not fts_query:
        return []
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT m.id, m.topic, m.summary, m.tags, m.created_at "
            "FROM memories_fts f "
            "JOIN memories m ON m.id = f.rowid "
            "WHERE memories_fts MATCH ? "
            "ORDER BY bm25(memories_fts) ASC, m.id DESC "
            "LIMIT ?",
            (fts_query, limit),
        ).fetchall()
    return [Memory(**dict(row)) for row in rows]


def list_tasks(
    *,
    status: str | None = "open",
    db_path: Path = DEFAULT_DB_PATH,
) -> list[Task]:
    with closing(_connect(db_path)) as conn:
        if status is None:
            rows = conn.execute(
                "SELECT id, person, source_app, description, due_at, status, "
                "reply_handle, created_at, updated_at FROM tasks ORDER BY id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, person, source_app, description, due_at, status, "
                "reply_handle, created_at, updated_at FROM tasks "
                "WHERE status = ? ORDER BY id ASC",
                (status,),
            ).fetchall()
    return [Task(**dict(row)) for row in rows]


def apply_memory_updates(
    *,
    fact_upserts: Iterable[tuple[str, str]] = (),
    fact_deletes: Iterable[str] = (),
    memories_add: Iterable[NewMemory] = (),
    tasks_add: Iterable[NewTask] = (),
    tasks_update: Iterable[TaskUpdate] = (),
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    clean_upserts = [
        (norm_key, value.strip())
        for raw_key, value in fact_upserts
        if (norm_key := _normalize_key(raw_key)) and value.strip()
    ]
    clean_deletes = [
        norm_key for raw_key in fact_deletes if (norm_key := _normalize_key(raw_key))
    ]
    clean_memories = [
        (
            mem.topic.strip(),
            mem.summary.strip(),
            " ".join(t.strip().lower() for t in mem.tags if t.strip()),
        )
        for mem in memories_add
        if mem.topic.strip() and mem.summary.strip()
    ]
    clean_tasks_add = [
        (
            _clean_optional(task.person),
            _clean_optional(task.source_app),
            task.description.strip(),
            _clean_optional(task.due_at),
            _clean_optional(task.reply_handle),
        )
        for task in tasks_add
        if task.description.strip()
    ]
    clean_tasks_update = list(tasks_update)

    if not (
        clean_upserts
        or clean_deletes
        or clean_memories
        or clean_tasks_add
        or clean_tasks_update
    ):
        return

    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        if clean_deletes:
            conn.executemany(
                "DELETE FROM facts WHERE key = ?",
                [(key,) for key in clean_deletes],
            )
        if clean_upserts:
            conn.executemany(
                "INSERT INTO facts (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
                [(key, value, now) for key, value in clean_upserts],
            )
        if clean_memories:
            conn.executemany(
                "INSERT INTO memories (topic, summary, tags, created_at) VALUES (?, ?, ?, ?)",
                [(topic, summary, tags, now) for topic, summary, tags in clean_memories],
            )
        if clean_tasks_add:
            conn.executemany(
                "INSERT INTO tasks (person, source_app, description, due_at, status, reply_handle, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'open', ?, ?, ?)",
                [
                    (person, source_app, description, due_at, reply_handle, now, now)
                    for person, source_app, description, due_at, reply_handle in clean_tasks_add
                ],
            )
        for upd in clean_tasks_update:
            fields: list[str] = []
            params: list[object] = []
            if upd.status is not None and upd.status.strip().lower() in VALID_TASK_STATUSES:
                fields.append("status = ?")
                params.append(upd.status.strip().lower())
            if upd.description is not None and upd.description.strip():
                fields.append("description = ?")
                params.append(upd.description.strip())
            if upd.due_at is not None:
                fields.append("due_at = ?")
                params.append(_clean_optional(upd.due_at))
            if fields:
                fields.append("updated_at = ?")
                params.extend([now, upd.id])
                conn.execute(
                    f"UPDATE tasks SET {', '.join(fields)} WHERE id = ?",
                    params,
                )


def add_notification(
    title: str,
    body: str,
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> Notification:
    clean_title = title.strip()
    clean_body = body.strip()
    if not clean_title or not clean_body:
        raise ValueError("notification title and body must not be empty")
    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO notifications (title, body, created_at, delivered) VALUES (?, ?, ?, 0)",
            (clean_title, clean_body, now),
        )
        notification_id = int(cursor.lastrowid)
    return Notification(
        id=notification_id,
        title=clean_title,
        body=clean_body,
        created_at=now,
        delivered=False,
    )


def list_pending_notifications(*, db_path: Path = DEFAULT_DB_PATH) -> list[Notification]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, title, body, created_at, delivered "
            "FROM notifications WHERE delivered = 0 ORDER BY id ASC"
        ).fetchall()
    return [
        Notification(
            id=row["id"],
            title=row["title"],
            body=row["body"],
            created_at=row["created_at"],
            delivered=bool(row["delivered"]),
        )
        for row in rows
    ]


def ack_notification(
    notification_id: int,
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> bool:
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "UPDATE notifications SET delivered = 1 WHERE id = ?",
            (notification_id,),
        )
    return cursor.rowcount > 0
