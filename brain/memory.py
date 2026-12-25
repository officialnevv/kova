from __future__ import annotations

import json
import os
import re
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_DB_PATH = Path(
    os.getenv("KOVA_DB_PATH") or Path(__file__).resolve().parent / "data" / "brain.db"
)
EVENT_LIMIT = 25
MEMORY_SEARCH_LIMIT = 5
PRESENCE_FRESH_SECONDS = 90
VALID_TASK_STATUSES = frozenset({"open", "done", "cancelled"})
VALID_NOTIFICATION_TARGETS = frozenset({"phone", "pc", "any"})
VALID_WORKFLOW_STATUSES = frozenset({"running", "done", "failed"})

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
    reminded INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    target TEXT NOT NULL DEFAULT 'phone',
    created_at TEXT NOT NULL,
    delivered INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS presence (
    device TEXT PRIMARY KEY,
    active INTEGER NOT NULL,
    fullscreen INTEGER NOT NULL DEFAULT 0,
    idle_seconds INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS social_replies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    reply_handle TEXT NOT NULL,
    person TEXT,
    source_app TEXT,
    text TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS clipboard (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    goal TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    current_step INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'failed')),
    context_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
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
    reminded: bool = False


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
    target: str = "phone"


@dataclass(slots=True)
class PresenceRecord:
    device: str
    active: bool
    fullscreen: bool
    idle_seconds: int
    updated_at: str


@dataclass(slots=True)
class ClipboardEntry:
    text: str
    source: str
    updated_at: str


@dataclass(slots=True)
class Workflow:
    id: int
    goal: str
    steps: list[dict]
    current_step: int
    status: str
    context: dict
    created_at: str
    updated_at: str


def _utc_now(now: datetime | None = None) -> str:
    dt = now or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if len(cleaned) < 10 or "T" not in cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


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


def _ensure_column(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in existing:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(SCHEMA_SQL)
    _ensure_column(conn, "notifications", "target", "TEXT NOT NULL DEFAULT 'phone'")
    _ensure_column(conn, "tasks", "reminded", "INTEGER NOT NULL DEFAULT 0")
    return conn


def _row_to_task(row: sqlite3.Row) -> Task:
    return Task(
        id=row["id"],
        person=row["person"],
        source_app=row["source_app"],
        description=row["description"],
        due_at=row["due_at"],
        status=row["status"],
        reply_handle=row["reply_handle"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        reminded=bool(row["reminded"]),
    )


def _row_to_workflow(row: sqlite3.Row) -> Workflow:
    return Workflow(
        id=row["id"],
        goal=row["goal"],
        steps=json.loads(row["steps_json"]),
        current_step=row["current_step"],
        status=row["status"],
        context=json.loads(row["context_json"]),
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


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
        # shortcut: hard-prunes beyond limit; daily consolidation summarizes the latest window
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
                "reply_handle, reminded, created_at, updated_at FROM tasks ORDER BY id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, person, source_app, description, due_at, status, "
                "reply_handle, reminded, created_at, updated_at FROM tasks "
                "WHERE status = ? ORDER BY id ASC",
                (status,),
            ).fetchall()
    return [_row_to_task(row) for row in rows]


def add_task(
    description: str,
    *,
    person: str | None = None,
    source_app: str | None = None,
    due_at: str | None = None,
    reply_handle: str | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Task:
    clean_desc = description.strip()
    if not clean_desc:
        raise ValueError("task description must not be empty")
    now = _utc_now()
    clean_person = _clean_optional(person)
    clean_app = _clean_optional(source_app)
    clean_due = _clean_optional(due_at)
    clean_handle = _clean_optional(reply_handle)
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO tasks (person, source_app, description, due_at, status, reply_handle, reminded, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'open', ?, 0, ?, ?)",
            (clean_person, clean_app, clean_desc, clean_due, clean_handle, now, now),
        )
        task_id = int(cursor.lastrowid)
    return Task(
        id=task_id,
        person=clean_person,
        source_app=clean_app,
        description=clean_desc,
        due_at=clean_due,
        status="open",
        reply_handle=clean_handle,
        created_at=now,
        updated_at=now,
        reminded=False,
    )


def get_task(task_id: int, *, db_path: Path = DEFAULT_DB_PATH) -> Task | None:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT id, person, source_app, description, due_at, status, "
            "reply_handle, reminded, created_at, updated_at FROM tasks WHERE id = ?",
            (task_id,),
        ).fetchone()
    return _row_to_task(row) if row else None


def list_due_unreminded_tasks(
    *,
    now: datetime | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> list[Task]:
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, person, source_app, description, due_at, status, "
            "reply_handle, reminded, created_at, updated_at FROM tasks "
            "WHERE status = 'open' AND reminded = 0 AND due_at IS NOT NULL "
            "ORDER BY id ASC"
        ).fetchall()
    due: list[Task] = []
    for row in rows:
        parsed = parse_iso_utc(row["due_at"])
        if parsed is not None and parsed <= cutoff:
            due.append(_row_to_task(row))
    return due


def mark_task_reminded(task_id: int, *, db_path: Path = DEFAULT_DB_PATH) -> bool:
    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "UPDATE tasks SET reminded = 1, updated_at = ? WHERE id = ?",
            (now, task_id),
        )
    return cursor.rowcount > 0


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
                "INSERT INTO tasks (person, source_app, description, due_at, status, reply_handle, reminded, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'open', ?, 0, ?, ?)",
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


def upsert_presence(
    device: str,
    active: bool,
    *,
    fullscreen: bool = False,
    idle_seconds: int = 0,
    now: datetime | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> PresenceRecord:
    ts = _utc_now(now)
    with closing(_connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO presence (device, active, fullscreen, idle_seconds, updated_at) "
            "VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(device) DO UPDATE SET "
            "active = excluded.active, fullscreen = excluded.fullscreen, "
            "idle_seconds = excluded.idle_seconds, updated_at = excluded.updated_at",
            (device, int(active), int(fullscreen), max(0, int(idle_seconds)), ts),
        )
    return PresenceRecord(
        device=device,
        active=active,
        fullscreen=fullscreen,
        idle_seconds=max(0, int(idle_seconds)),
        updated_at=ts,
    )


def get_presence(device: str, *, db_path: Path = DEFAULT_DB_PATH) -> PresenceRecord | None:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT device, active, fullscreen, idle_seconds, updated_at "
            "FROM presence WHERE device = ?",
            (device,),
        ).fetchone()
    if not row:
        return None
    return PresenceRecord(
        device=row["device"],
        active=bool(row["active"]),
        fullscreen=bool(row["fullscreen"]),
        idle_seconds=row["idle_seconds"],
        updated_at=row["updated_at"],
    )


def active_device(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    max_age_seconds: int = PRESENCE_FRESH_SECONDS,
    now: datetime | None = None,
) -> str:
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(
        seconds=max_age_seconds
    )
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT device, active, updated_at FROM presence WHERE active = 1 "
            "ORDER BY updated_at DESC"
        ).fetchall()
    for row in rows:
        updated = parse_iso_utc(row["updated_at"])
        if updated is not None and updated >= cutoff:
            return str(row["device"])
    return "phone"


def preferred_notification_target(
    *,
    db_path: Path = DEFAULT_DB_PATH,
    max_age_seconds: int = PRESENCE_FRESH_SECONDS,
    now: datetime | None = None,
) -> str:
    record = get_presence("pc", db_path=db_path)
    if record is None or not record.active or record.fullscreen:
        return "phone"
    updated = parse_iso_utc(record.updated_at)
    if updated is None:
        return "phone"
    cutoff = (now or datetime.now(timezone.utc)).astimezone(timezone.utc) - timedelta(
        seconds=max_age_seconds
    )
    return "pc" if updated >= cutoff else "phone"


def add_notification(
    title: str,
    body: str,
    *,
    target: str = "phone",
    db_path: Path = DEFAULT_DB_PATH,
) -> Notification:
    clean_title = title.strip()
    clean_body = body.strip()
    if not clean_title or not clean_body:
        raise ValueError("notification title and body must not be empty")
    resolved_target = (
        preferred_notification_target(db_path=db_path)
        if target == "auto"
        else target
    )
    if resolved_target not in VALID_NOTIFICATION_TARGETS:
        raise ValueError(f"invalid notification target: {target!r}")
    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO notifications (title, body, target, created_at, delivered) "
            "VALUES (?, ?, ?, ?, 0)",
            (clean_title, clean_body, resolved_target, now),
        )
        notification_id = int(cursor.lastrowid)
    return Notification(
        id=notification_id,
        title=clean_title,
        body=clean_body,
        created_at=now,
        delivered=False,
        target=resolved_target,
    )


def list_pending_notifications(
    *,
    target: str = "phone",
    db_path: Path = DEFAULT_DB_PATH,
) -> list[Notification]:
    with closing(_connect(db_path)) as conn:
        rows = conn.execute(
            "SELECT id, title, body, target, created_at, delivered "
            "FROM notifications "
            "WHERE delivered = 0 AND (target = ? OR target = 'any') "
            "ORDER BY id ASC",
            (target,),
        ).fetchall()
    return [
        Notification(
            id=row["id"],
            title=row["title"],
            body=row["body"],
            created_at=row["created_at"],
            delivered=bool(row["delivered"]),
            target=row["target"],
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


def set_clipboard(
    text: str,
    source: str,
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> ClipboardEntry:
    now = _utc_now()
    clean_source = source.strip() or "unknown"
    with closing(_connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO clipboard (id, text, source, updated_at) VALUES (1, ?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET "
            "text = excluded.text, source = excluded.source, updated_at = excluded.updated_at",
            (text, clean_source, now),
        )
    return ClipboardEntry(text=text, source=clean_source, updated_at=now)


def get_clipboard(*, db_path: Path = DEFAULT_DB_PATH) -> ClipboardEntry:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT text, source, updated_at FROM clipboard WHERE id = 1"
        ).fetchone()
    if not row:
        return ClipboardEntry(text="", source="", updated_at="")
    return ClipboardEntry(
        text=row["text"],
        source=row["source"],
        updated_at=row["updated_at"],
    )


def create_workflow(
    goal: str,
    steps: list[dict],
    *,
    context: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Workflow:
    clean_goal = goal.strip()
    if not clean_goal or not steps:
        raise ValueError("workflow requires a non-empty goal and at least one step")
    now = _utc_now()
    ctx = dict(context) if context else {}
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            "INSERT INTO workflows (goal, steps_json, current_step, status, context_json, created_at, updated_at) "
            "VALUES (?, ?, 0, 'running', ?, ?, ?)",
            (clean_goal, json.dumps(steps), json.dumps(ctx), now, now),
        )
        workflow_id = int(cursor.lastrowid)
    return Workflow(
        id=workflow_id,
        goal=clean_goal,
        steps=list(steps),
        current_step=0,
        status="running",
        context=ctx,
        created_at=now,
        updated_at=now,
    )


def list_workflows(
    *,
    status: str | None = "running",
    db_path: Path = DEFAULT_DB_PATH,
) -> list[Workflow]:
    with closing(_connect(db_path)) as conn:
        if status is None:
            rows = conn.execute(
                "SELECT id, goal, steps_json, current_step, status, context_json, created_at, updated_at "
                "FROM workflows ORDER BY id ASC"
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, goal, steps_json, current_step, status, context_json, created_at, updated_at "
                "FROM workflows WHERE status = ? ORDER BY id ASC",
                (status,),
            ).fetchall()
    return [_row_to_workflow(row) for row in rows]


def get_workflow(workflow_id: int, *, db_path: Path = DEFAULT_DB_PATH) -> Workflow | None:
    with closing(_connect(db_path)) as conn:
        row = conn.execute(
            "SELECT id, goal, steps_json, current_step, status, context_json, created_at, updated_at "
            "FROM workflows WHERE id = ?",
            (workflow_id,),
        ).fetchone()
    return _row_to_workflow(row) if row else None


def update_workflow(
    workflow_id: int,
    *,
    current_step: int | None = None,
    status: str | None = None,
    context: dict | None = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> bool:
    fields: list[str] = []
    params: list[object] = []
    if current_step is not None:
        fields.append("current_step = ?")
        params.append(current_step)
    if status is not None:
        if status not in VALID_WORKFLOW_STATUSES:
            raise ValueError(f"invalid workflow status: {status!r}")
        fields.append("status = ?")
        params.append(status)
    if context is not None:
        fields.append("context_json = ?")
        params.append(json.dumps(context))
    if not fields:
        return False
    fields.append("updated_at = ?")
    params.extend([_utc_now(), workflow_id])
    with closing(_connect(db_path)) as conn, conn:
        cursor = conn.execute(
            f"UPDATE workflows SET {', '.join(fields)} WHERE id = ?",
            params,
        )
    return cursor.rowcount > 0


def get_meta(key: str, *, db_path: Path = DEFAULT_DB_PATH) -> str | None:
    with closing(_connect(db_path)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else None


def set_meta(key: str, value: str, *, db_path: Path = DEFAULT_DB_PATH) -> None:
    now = _utc_now()
    with closing(_connect(db_path)) as conn, conn:
        conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (key, value, now),
        )
