"""中继的 SQLite 存储层。

只负责读写，不做任何协议判断；判断在 core.py 里完成。所有表都是普通表，
方便用 sqlite3 命令行直接查看。消息正文以 JSON 原样保存，被拒的消息也写入。
"""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens (
    token_hash TEXT PRIMARY KEY,
    agent      TEXT,                 -- 为空表示纯主人令牌
    principal  TEXT NOT NULL,
    label      TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cards (
    agent      TEXT PRIMARY KEY,
    body       TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS mandates (
    id         TEXT PRIMARY KEY,
    agent      TEXT NOT NULL,
    principal  TEXT NOT NULL,
    body       TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id         TEXT PRIMARY KEY,
    state      TEXT NOT NULL,
    body       TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    seq          INTEGER PRIMARY KEY AUTOINCREMENT,
    id           TEXT NOT NULL,
    session      TEXT,
    from_id      TEXT NOT NULL,
    on_behalf_of TEXT,
    type         TEXT,
    status       TEXT NOT NULL,      -- accepted | rejected
    reasons      TEXT NOT NULL,      -- JSON 数组
    effective    TEXT,
    body         TEXT NOT NULL,      -- 原始消息 JSON
    received_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS messages_by_id ON messages(id);
CREATE INDEX IF NOT EXISTS messages_by_session ON messages(session, seq);
CREATE TABLE IF NOT EXISTS outbox (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    recipient  TEXT NOT NULL,         -- Agent ID 或 principal:<主人ID>
    kind       TEXT NOT NULL,         -- message | notice
    payload    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    acked      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS outbox_by_recipient ON outbox(recipient, acked, seq);
CREATE TABLE IF NOT EXISTS trust (
    principal TEXT NOT NULL,
    peer      TEXT NOT NULL,
    class     TEXT NOT NULL,
    level     TEXT NOT NULL,
    streak    INTEGER NOT NULL DEFAULT 0,
    sent      INTEGER NOT NULL DEFAULT 0,
    edited    INTEGER NOT NULL DEFAULT 0,
    revoked   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (principal, peer, class)
);
CREATE TABLE IF NOT EXISTS escalations (
    message_id TEXT PRIMARY KEY,
    session    TEXT NOT NULL,
    ref        TEXT NOT NULL,
    status     TEXT NOT NULL          -- open | decided
);
"""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class Store:
    """SQLite 封装。一个进程内只用一个实例，在事件循环线程里调用。"""

    def __init__(self, path: str | Path) -> None:
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        if self.path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)

    def close(self) -> None:
        self.db.close()

    # ------------------------------------------------------------------
    # 令牌
    # ------------------------------------------------------------------
    def issue_token(self, principal: str, agent: str | None, label: str | None, now: datetime) -> str:
        # 固定前缀：令牌不会以 "-" 开头，避免被命令行当作选项
        token = "pr_" + secrets.token_urlsafe(32)
        self.db.execute(
            "INSERT INTO tokens (token_hash, agent, principal, label, created_at) VALUES (?, ?, ?, ?, ?)",
            (hash_token(token), agent, principal, label, iso(now)),
        )
        return token

    def lookup_token(self, token: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM tokens WHERE token_hash = ?", (hash_token(token),)).fetchone()

    # ------------------------------------------------------------------
    # 名片、授权书、会话
    # ------------------------------------------------------------------
    def put_card(self, agent: str, card: dict[str, Any], now: datetime) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO cards (agent, body, updated_at) VALUES (?, ?, ?)",
            (agent, json.dumps(card, ensure_ascii=False), iso(now)),
        )

    def put_mandate(self, mandate: dict[str, Any], now: datetime) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO mandates (id, agent, principal, body, updated_at) VALUES (?, ?, ?, ?, ?)",
            (mandate["id"], mandate["agent"], mandate["principal"], json.dumps(mandate, ensure_ascii=False), iso(now)),
        )

    def get_mandate(self, mandate_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT body FROM mandates WHERE id = ?", (mandate_id,)).fetchone()
        return json.loads(row["body"]) if row else None

    def mandates_by_agent(self) -> dict[str, dict[str, Any]]:
        """每个 Agent 最近登记的授权书（同一 Agent 只保留一份，与校验器的索引一致）。"""
        rows = self.db.execute("SELECT agent, body FROM mandates ORDER BY updated_at").fetchall()
        return {row["agent"]: json.loads(row["body"]) for row in rows}

    def principal_of_agent(self, agent: str) -> str | None:
        row = self.db.execute(
            "SELECT principal FROM mandates WHERE agent = ? ORDER BY updated_at DESC LIMIT 1", (agent,)
        ).fetchone()
        return row["principal"] if row else None

    def put_session(self, session: dict[str, Any], created_at: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO sessions (id, state, body, created_at) VALUES (?, ?, ?, ?)",
            (session["id"], session["state"], json.dumps(session, ensure_ascii=False), created_at),
        )

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self.db.execute("SELECT body FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return json.loads(row["body"]) if row else None

    def sessions_in_states(self, states: tuple[str, ...]) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in states)
        rows = self.db.execute(f"SELECT body FROM sessions WHERE state IN ({marks})", states).fetchall()
        return [json.loads(row["body"]) for row in rows]

    # ------------------------------------------------------------------
    # 消息
    # ------------------------------------------------------------------
    def add_message(
        self,
        msg: dict[str, Any],
        status: str,
        reasons: list[str],
        effective: str | None,
        now: datetime,
    ) -> int:
        cursor = self.db.execute(
            "INSERT INTO messages (id, session, from_id, on_behalf_of, type, status, reasons, effective, body, received_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(msg.get("id", "")),
                msg.get("session"),
                str(msg.get("from", "")),
                msg.get("on_behalf_of"),
                msg.get("type"),
                status,
                json.dumps(reasons, ensure_ascii=False),
                effective,
                json.dumps(msg, ensure_ascii=False),
                iso(now),
            ),
        )
        return int(cursor.lastrowid)

    def accepted_message(self, message_id: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT body FROM messages WHERE id = ? AND status = 'accepted' ORDER BY seq LIMIT 1", (message_id,)
        ).fetchone()
        return json.loads(row["body"]) if row else None

    def accepted_messages(self, session_id: str) -> list[dict[str, Any]]:
        rows = self.db.execute(
            "SELECT body FROM messages WHERE session = ? AND status = 'accepted' ORDER BY seq", (session_id,)
        ).fetchall()
        return [json.loads(row["body"]) for row in rows]

    def all_message_rows(self, session_id: str) -> list[sqlite3.Row]:
        return self.db.execute("SELECT * FROM messages WHERE session = ? ORDER BY seq", (session_id,)).fetchall()

    # ------------------------------------------------------------------
    # 投递队列（离线补发）
    # ------------------------------------------------------------------
    def enqueue(self, recipient: str, kind: str, payload: dict[str, Any], now: datetime) -> sqlite3.Row:
        cursor = self.db.execute(
            "INSERT INTO outbox (recipient, kind, payload, created_at) VALUES (?, ?, ?, ?)",
            (recipient, kind, json.dumps(payload, ensure_ascii=False), iso(now)),
        )
        return self.db.execute("SELECT * FROM outbox WHERE seq = ?", (cursor.lastrowid,)).fetchone()

    def undelivered(self, recipient: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM outbox WHERE recipient = ? AND acked = 0 ORDER BY seq", (recipient,)
        ).fetchall()

    def ack(self, recipient: str, seq: int) -> bool:
        cursor = self.db.execute(
            "UPDATE outbox SET acked = 1 WHERE seq = ? AND recipient = ? AND acked = 0", (seq, recipient)
        )
        return cursor.rowcount > 0

    # ------------------------------------------------------------------
    # 信任记录
    # ------------------------------------------------------------------
    def trust_records(self, principal: str | None = None) -> list[dict[str, Any]]:
        if principal is None:
            rows = self.db.execute("SELECT * FROM trust ORDER BY principal, peer, class").fetchall()
        else:
            rows = self.db.execute(
                "SELECT * FROM trust WHERE principal = ? ORDER BY peer, class", (principal,)
            ).fetchall()
        return [dict(row) for row in rows]

    def get_trust(self, principal: str, peer: str, msg_class: str) -> dict[str, Any] | None:
        row = self.db.execute(
            "SELECT * FROM trust WHERE principal = ? AND peer = ? AND class = ?", (principal, peer, msg_class)
        ).fetchone()
        return dict(row) if row else None

    def put_trust(self, record: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO trust (principal, peer, class, level, streak, sent, edited, revoked)"
            " VALUES (:principal, :peer, :class, :level, :streak, :sent, :edited, :revoked)",
            record,
        )

    # ------------------------------------------------------------------
    # 升级
    # ------------------------------------------------------------------
    def open_escalations(self, session_id: str) -> list[sqlite3.Row]:
        return self.db.execute(
            "SELECT * FROM escalations WHERE session = ? AND status = 'open'", (session_id,)
        ).fetchall()

    def find_open_escalation(self, message_id: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT * FROM escalations WHERE message_id = ? AND status = 'open'", (message_id,)
        ).fetchone()

    def add_escalation(self, message_id: str, session_id: str, ref: str) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO escalations (message_id, session, ref, status) VALUES (?, ?, ?, 'open')",
            (message_id, session_id, ref),
        )

    def set_escalation_status(self, message_id: str, status: str) -> None:
        self.db.execute("UPDATE escalations SET status = ? WHERE message_id = ?", (status, message_id))
