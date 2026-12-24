"""SQLite storage. One connection, WAL mode, a lock around writes. Small on purpose."""
from __future__ import annotations

import json
import os
import sqlite3
import threading
from typing import Any, Iterable, Optional

from . import timeutil
from .config import settings

_conn: Optional[sqlite3.Connection] = None
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,            -- short hash of the API key (safe to log)
    api_key TEXT NOT NULL,
    label TEXT,
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS shipments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT NOT NULL,
    awb TEXT NOT NULL,
    ndr_id TEXT NOT NULL DEFAULT '',
    brand TEXT, reason_code TEXT, courier_remark TEXT, attempt_no INTEGER, attempted_at TEXT,
    payment_mode TEXT, cod_amount REAL,
    customer_name TEXT, phone TEXT, preferred_language TEXT,
    line1 TEXT, landmark TEXT, city TEXT, pincode TEXT,
    items_json TEXT, raw_json TEXT,
    source TEXT, first_seen_at TEXT,
    UNIQUE (tenant_id, awb, ndr_id)
);
CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    shipment_id INTEGER NOT NULL,
    tenant_id TEXT NOT NULL,
    awb TEXT NOT NULL,
    source TEXT,                    -- poll | webhook | eval | manual
    language TEXT,
    state TEXT,                     -- await_intent | await_slot | await_address | await_confirm | done
    status TEXT,                    -- active | resolved | closed | handoff
    outcome TEXT,                   -- reattempt_scheduled | address_updated | prepaid_switched | rto_confirmed |
                                    -- opted_out | closed_abuse | no_reply | needs_ops
    mode TEXT DEFAULT 'agent',      -- agent | human
    draft_json TEXT DEFAULT '{}',
    proposal_json TEXT,
    clarify_count INTEGER DEFAULT 0,
    reminder_count INTEGER DEFAULT 0,
    opted_out INTEGER DEFAULT 0,
    handoff_reason TEXT,
    next_timer_at TEXT,
    created_at TEXT, first_reply_at TEXT, resolved_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_conv_shipment ON conversations(shipment_id);
CREATE INDEX IF NOT EXISTS idx_conv_timer ON conversations(next_timer_at);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    sender TEXT NOT NULL,           -- agent | customer | ops
    text TEXT NOT NULL,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_msg_conv ON messages(conversation_id, id);
CREATE TABLE IF NOT EXISTS events (  -- the per-shipment timeline
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tenant_id TEXT, awb TEXT, conversation_id TEXT,
    type TEXT NOT NULL,
    detail_json TEXT,
    created_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_awb ON events(tenant_id, awb, id);
CREATE TABLE IF NOT EXISTS actions (  -- write-back outbox; idem_key is saved BEFORE the request is sent
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    idem_key TEXT NOT NULL UNIQUE,
    tenant_id TEXT, awb TEXT, conversation_id TEXT,
    kind TEXT NOT NULL,             -- reattempt | address | prepaid | rto | opt_out
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,           -- pending | succeeded | rejected | failed
    attempts INTEGER DEFAULT 0,
    http_status INTEGER, last_error TEXT, response_json TEXT,
    created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS opt_outs (
    phone_hash TEXT PRIMARY KEY,
    awb TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT, model TEXT,
    prompt_masked TEXT, response TEXT,
    prompt_tokens INTEGER, completion_tokens INTEGER, cost_inr REAL,
    latency_ms INTEGER, ok INTEGER, error TEXT, created_at TEXT
);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);
"""


def now() -> str:
    return timeutil.now_utc_iso()


def init(path: Optional[str] = None) -> None:
    """Open (or re-open) the database. Tests call init(':memory:')."""
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
        path = path or settings.db_path
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        _conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        _conn.row_factory = sqlite3.Row
        if path != ":memory:":
            _conn.execute("PRAGMA journal_mode=WAL")
        _conn.execute("PRAGMA synchronous=NORMAL")
        _conn.executescript(SCHEMA)


def _c() -> sqlite3.Connection:
    if _conn is None:
        init()
    assert _conn is not None
    return _conn


def execute(sql: str, params: Iterable[Any] = ()) -> int:
    with _lock:
        cur = _c().execute(sql, tuple(params))
        return cur.lastrowid if sql.lstrip().upper().startswith("INSERT") else cur.rowcount


def all(sql: str, params: Iterable[Any] = ()) -> list[dict]:  # noqa: A001 - short name on purpose
    with _lock:
        return [dict(r) for r in _c().execute(sql, tuple(params)).fetchall()]


def one(sql: str, params: Iterable[Any] = ()) -> Optional[dict]:
    with _lock:
        row = _c().execute(sql, tuple(params)).fetchone()
        return dict(row) if row else None


def scalar(sql: str, params: Iterable[Any] = ()) -> Any:
    with _lock:
        row = _c().execute(sql, tuple(params)).fetchone()
        return row[0] if row else None


def update(table: str, row_id: Any, **fields: Any) -> None:
    if not fields:
        return
    cols = ", ".join(f"{k} = ?" for k in fields)
    execute(f"UPDATE {table} SET {cols} WHERE id = ?", [*fields.values(), row_id])


def add_event(tenant_id: str, awb: str, conversation_id: Optional[str], type_: str, detail: Optional[dict] = None) -> None:
    """Append to the shipment timeline. `detail` must never contain raw phone numbers or message text."""
    execute(
        "INSERT INTO events(tenant_id, awb, conversation_id, type, detail_json, created_at) VALUES (?,?,?,?,?,?)",
        (tenant_id, awb, conversation_id, type_, json.dumps(detail or {}, ensure_ascii=False), now()),
    )


def kv_get(key: str) -> Optional[str]:
    return scalar("SELECT v FROM kv WHERE k = ?", (key,))


def kv_set(key: str, value: str) -> None:
    execute("INSERT INTO kv(k, v) VALUES (?, ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (key, value))
