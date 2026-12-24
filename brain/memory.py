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


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _normalize_key(raw: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", raw.strip().lower()).strip("_")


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
        # shortcut: hard-prunes beyond limit; revisit if Tier 1.4 summarizes older events from this table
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


def apply_fact_changes(
    upserts: Iterable[tuple[str, str]],
    deletes: Iterable[str],
    *,
    db_path: Path = DEFAULT_DB_PATH,
) -> None:
    clean_upserts = [
        (norm_key, value.strip())
        for raw_key, value in upserts
        if (norm_key := _normalize_key(raw_key)) and value.strip()
    ]
    clean_deletes = [
        norm_key for raw_key in deletes if (norm_key := _normalize_key(raw_key))
    ]
    if not clean_upserts and not clean_deletes:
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
