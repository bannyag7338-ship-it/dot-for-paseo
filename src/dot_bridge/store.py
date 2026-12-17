"""Atomic SQLite WAL store for batches, tasks, leases, MCP Event subscriptions, and wake logs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TypeVar

from cryptography.fernet import Fernet

from . import idle_radar
from .config import FeatureSettings, PilotIsolationError, PilotSettings, pilot_features
from .errors import BridgeError
from .notifier import normalize_paseo_agent_id

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

EVENT_NAME = "bridge.tasks.available"
EVENT_SCHEMA: dict[str, Any] = {
    "name": EVENT_NAME,
    "description": "Fired when a new batch of queued research tasks is ready to be claimed.",
    "delivery": ["webhook"],
    "inputSchema": {
        "type": "object",
        "properties": {
            "channel": {
                "type": "string",
                "default": "default",
                "minLength": 1,
                "maxLength": 128,
                "pattern": r"^[\w.-]+$",
                "description": "Bridge channel to monitor (default: default).",
            },
        },
        "additionalProperties": False,
    },
    "payloadSchema": {
        "type": "object",
        "properties": {
            "batch_id": {"type": "string"},
            "title": {"type": "string"},
            "channel": {"type": "string"},
            "queued_count": {"type": "integer"},
            "created_at": {"type": "string"},
        },
        "required": ["batch_id", "title", "channel", "queued_count", "created_at"],
        "additionalProperties": False,
    },
}


def iso8601(ts: float | None = None) -> str:
    value = time.time() if ts is None else ts
    return datetime.fromtimestamp(value, tz=UTC).isoformat().replace("+00:00", "Z")


DOT_MODES = ("persistent", "standard", "unknown")
MAX_CLAIM_REQUEST_ID_LEN = 128
CLAIM_REQUEST_RETENTION_SECONDS = 24 * 3600


def _clean_dot_mode(mode: str | None) -> str | None:
    if mode is None:
        return None
    if mode not in DOT_MODES:
        raise BridgeError("invalid_dot_mode", f"dot_mode must be one of {list(DOT_MODES)}.", 422)
    return mode


def _canonical_hash(obj: Any) -> str:
    raw = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class _QueueConnection(sqlite3.Connection):
    # Each store operation owns a fresh connection. Coalesce snapshot requests
    # within that transaction, and never publish a rolled-back change.
    snapshot_dirty = False


class BridgeStore:
    """Short atomic SQLite transactions (`BEGIN IMMEDIATE`); network calls never run inside DB."""

    def __init__(
        self,
        db_path: Path,
        storage_key: str,
        *,
        max_active_tasks: int = 6,
        default_lease_seconds: int = 900,
        fallback_delay_seconds: int = 120,
        owner_user_id: str = "owner",
        state_snapshot_path: Path | None = None,
        pilot: PilotSettings | None = None,
        features: FeatureSettings | None = None,
        pilot_identity: str | None = None,
        idle_enabled: bool = False,
    ) -> None:
        # Pilot behavior is fully inert unless explicitly enabled (legacy-compatible).
        self.pilot: PilotSettings | None = pilot if pilot is not None and pilot.enabled else None
        self.features = pilot_features(self.pilot) if self.pilot else (features or FeatureSettings())
        self._pilot_identity = pilot_identity
        self.idle_enabled = idle_enabled and self.pilot is None and idle_radar.content_available()
        self._snapshot_lock = threading.Lock()
        self.db_path = Path(db_path)
        self._fernet = Fernet(storage_key.encode("ascii"))
        self.max_active_tasks = max(1, min(max_active_tasks, 30))
        self.default_lease_seconds = default_lease_seconds
        self.fallback_delay_seconds = fallback_delay_seconds
        self.owner_user_id = owner_user_id
        self.state_snapshot_path = Path(state_snapshot_path) if state_snapshot_path else None

    def _connect(self) -> _QueueConnection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if self.db_path.is_symlink():
            raise BridgeError("invalid_db", "Bridge database must not be a symlink.", 500)
        fd = os.open(self.db_path, os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        conn = sqlite3.connect(self.db_path, timeout=10, factory=_QueueConnection)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _execute(self, fn: Callable[[sqlite3.Connection], _T], *, write: bool = True) -> _T:
        with closing(self._connect()) as db, db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            result = fn(db)
        if db.snapshot_dirty and self.state_snapshot_path is not None:
            self._write_snapshot_sync()
        return result

    async def run(self, fn: Callable[[sqlite3.Connection], _T], *, write: bool = True) -> _T:
        return await asyncio.to_thread(self._execute, fn, write=write)

    def _encrypt(self, value: str) -> str:
        return self._fernet.encrypt(value.encode("utf-8")).decode("ascii")

    def _decrypt(self, token: str | None) -> str | None:
        if not token:
            return None
        return self._fernet.decrypt(token.encode("ascii")).decode("utf-8")

    def _check_database_identity(self, db: sqlite3.Connection) -> None:
        """Before queue or OAuth migrations, reserve a fresh pilot DB for one config."""
        expected = self._pilot_identity
        with db:
            db.execute("BEGIN IMMEDIATE")
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            if "pilot_database_identity" in tables:
                row = db.execute("SELECT config_path FROM pilot_database_identity WHERE id=1").fetchone()
                if expected is None or row is None or row[0] != expected:
                    raise PilotIsolationError("pilot: database is reserved for a different pilot config.")
            elif expected is not None:
                if tables:
                    raise PilotIsolationError("pilot: use a fresh database; existing database has no pilot identity.")
                db.execute("CREATE TABLE pilot_database_identity ("
                           "id INTEGER PRIMARY KEY CHECK (id=1), config_path TEXT NOT NULL)")
                db.execute("INSERT INTO pilot_database_identity VALUES (1, ?)", (expected,))

    async def initialize(self) -> None:
        def setup(db: sqlite3.Connection) -> None:
            self._check_database_identity(db)
            try:
                db.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError:
                pass
            db.executescript(
                """
                BEGIN IMMEDIATE;
                CREATE TABLE IF NOT EXISTS bridge_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                INSERT OR IGNORE INTO bridge_meta (key, value) VALUES ('revoke_epoch', '0');

                CREATE TABLE IF NOT EXISTS subscriptions (
                    subscription_id TEXT PRIMARY KEY,
                    event_name TEXT NOT NULL,
                    owner TEXT NOT NULL,
                    grant_id TEXT,
                    channel TEXT NOT NULL,
                    delivery_url TEXT NOT NULL,
                    secret_enc TEXT NOT NULL,
                    old_secret_enc TEXT,
                    old_secret_until REAL,
                    verified_at REAL NOT NULL DEFAULT 0,
                    expires_at REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(event_name, owner, channel, delivery_url)
                );

                CREATE TABLE IF NOT EXISTS deliveries (
                    delivery_id TEXT PRIMARY KEY,
                    subscription_id TEXT NOT NULL REFERENCES subscriptions(subscription_id)
                        ON DELETE CASCADE,
                    batch_id TEXT NOT NULL,
                    event_name TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at REAL NOT NULL,
                    leased_until REAL,
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS batches (
                    batch_id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT 'default',
                    instructions TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    notify_paseo_agent_id TEXT,
                    notify_status TEXT,
                    notified_at REAL,
                    notify_error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS batch_requests (
                    request_id TEXT PRIMARY KEY NOT NULL,
                    input_hash TEXT NOT NULL,
                    batch_id TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
                    response_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tasks (
                    task_id TEXT PRIMARY KEY,
                    batch_id TEXT NOT NULL REFERENCES batches(batch_id) ON DELETE CASCADE,
                    seq INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    prompt TEXT NOT NULL,
                    skill_names_json TEXT NOT NULL DEFAULT '[]',
                    context_refs_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL,
                    claim_token TEXT,
                    claimed_by TEXT,
                    lease_until REAL,
                    attempt INTEGER NOT NULL DEFAULT 0,
                    max_attempts INTEGER NOT NULL DEFAULT 3,
                    result_json TEXT,
                    sources_json TEXT,
                    unverified_json TEXT,
                    error TEXT,
                    submit_hash TEXT,
                    submit_idempotency_key TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_tasks_batch_seq ON tasks(batch_id, seq);
                CREATE INDEX IF NOT EXISTS idx_tasks_status_lease ON tasks(status, lease_until);

                -- Never import unscoped claim_requests from older pilot builds:
                -- their worker_id did not identify the authenticated account.
                CREATE TABLE IF NOT EXISTS claim_replays (
                    scope TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    input_hash TEXT NOT NULL,
                    claims_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    PRIMARY KEY (scope, request_id)
                );
                CREATE INDEX IF NOT EXISTS idx_claim_replays_created ON claim_replays(created_at);

                CREATE TABLE IF NOT EXISTS task_progress (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL REFERENCES tasks(task_id) ON DELETE CASCADE,
                    claim_token TEXT NOT NULL,
                    idempotency_key TEXT NOT NULL,
                    message TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(task_id, idempotency_key)
                );

                CREATE INDEX IF NOT EXISTS idx_task_progress_latest ON task_progress(task_id, id DESC);

                CREATE TABLE IF NOT EXISTS wake_log (
                    batch_id TEXT PRIMARY KEY REFERENCES batches(batch_id) ON DELETE CASCADE,
                    wake_epoch INTEGER NOT NULL DEFAULT 1,
                    event_attempted_at REAL,
                    event_delivery_count INTEGER NOT NULL DEFAULT 0,
                    event_delivered_at REAL,
                    fallback_due_at REAL,
                    smtp_sent_at REAL,
                    smtp_sent_epoch INTEGER NOT NULL DEFAULT 0,
                    smtp_attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT,
                    updated_at REAL NOT NULL
                );
                """
            )
            # Online idempotent migration for pre-existing local databases.
            sub_cols = {r["name"] for r in db.execute("PRAGMA table_info(subscriptions)").fetchall()}
            if "grant_id" not in sub_cols:
                db.execute("ALTER TABLE subscriptions ADD COLUMN grant_id TEXT")
            if "old_secret_until" not in sub_cols:
                db.execute("ALTER TABLE subscriptions ADD COLUMN old_secret_until REAL")
            if "verified_at" not in sub_cols:
                db.execute("ALTER TABLE subscriptions ADD COLUMN verified_at REAL NOT NULL DEFAULT 0")
            wake_cols = {r["name"] for r in db.execute("PRAGMA table_info(wake_log)").fetchall()}
            if "slot_blocked" not in wake_cols:
                db.execute("ALTER TABLE wake_log ADD COLUMN slot_blocked INTEGER NOT NULL DEFAULT 0")
            if "wake_epoch" not in wake_cols:
                db.execute("ALTER TABLE wake_log ADD COLUMN wake_epoch INTEGER NOT NULL DEFAULT 1")
            if "smtp_sent_epoch" not in wake_cols:
                db.execute("ALTER TABLE wake_log ADD COLUMN smtp_sent_epoch INTEGER NOT NULL DEFAULT 0")
            task_cols = {r["name"] for r in db.execute("PRAGMA table_info(tasks)").fetchall()}
            for col, ddl in (
                ("persistent_requested", "INTEGER NOT NULL DEFAULT 0"),
                ("reported_mode", "TEXT"),
                ("reported_at", "REAL"),
                ("lease_seconds", "INTEGER"),
                ("deadline_at", "REAL"),
                ("last_claim_token", "TEXT"),
                ("grace_until", "REAL"),
            ):
                if col not in task_cols:
                    db.execute(f"ALTER TABLE tasks ADD COLUMN {col} {ddl}")
            batch_cols = {r["name"] for r in db.execute("PRAGMA table_info(batches)").fetchall()}
            if "notify_paseo_agent_id" not in batch_cols:
                db.execute("ALTER TABLE batches ADD COLUMN notify_paseo_agent_id TEXT")
            if "notify_status" not in batch_cols:
                db.execute("ALTER TABLE batches ADD COLUMN notify_status TEXT")
            if "notified_at" not in batch_cols:
                db.execute("ALTER TABLE batches ADD COLUMN notified_at REAL")
            if "notify_error" not in batch_cols:
                db.execute("ALTER TABLE batches ADD COLUMN notify_error TEXT")

            delivery_cols = {r["name"] for r in db.execute("PRAGMA table_info(deliveries)")}
            if "slot_signal" not in delivery_cols:
                # NULL for ordinary deliveries, including pre-upgrade leases.
                db.execute("ALTER TABLE deliveries ADD COLUMN slot_signal TEXT")
            if "wake_epoch" not in delivery_cols:
                # Legacy recoveries left old retries pending. Epoch zero quarantines
                # unproven rows, including successes, even if the new wake is #1.
                db.execute("ALTER TABLE deliveries ADD COLUMN wake_epoch INTEGER NOT NULL DEFAULT 0")
                # Each wake used one timestamp and one payload across subscriptions.
                # For tied timestamps use the last inserted event, not retry updated_at.
                db.execute("""
                    WITH latest AS (
                        SELECT MAX(d.rowid) AS last_id, w.wake_epoch AS epoch
                        FROM deliveries d JOIN wake_log w ON w.batch_id=d.batch_id
                        WHERE d.created_at=w.event_attempted_at
                        GROUP BY d.batch_id, w.wake_epoch
                    )
                    UPDATE deliveries AS d SET wake_epoch=l.epoch
                    FROM latest l JOIN deliveries e ON e.rowid=l.last_id
                    WHERE d.batch_id=e.batch_id AND d.created_at=e.created_at
                      AND d.payload_json=e.payload_json
                """)
                # NULL attempt = no subscription. Missing log = rebuild below only
                # for queued work; never replay an unidentified event.
                db.execute("UPDATE deliveries SET status='cancelled', leased_until=NULL "
                           "WHERE wake_epoch=0 AND status='pending'")
            now = time.time()
            if self.idle_enabled:
                idle_radar.initialize(db, now)
            # A missing wake or a disabled worker invalidates a pending radar;
            # never rebuild it as a normal fan-out with SMTP fallback.
            self._reconcile_idle(db, now)
            missing = db.execute(
                "SELECT b.batch_id, b.title, b.channel, SUM(t.status='queued') AS queued_count "
                "FROM batches b JOIN tasks t USING(batch_id) LEFT JOIN wake_log w USING(batch_id) "
                "WHERE w.batch_id IS NULL AND b.status NOT IN ('completed','failed','cancelled') "
                "AND t.status IN ('queued','claimed','running') GROUP BY b.batch_id"
            ).fetchall()
            for row in missing:
                pending = db.execute(
                    "SELECT count(*) FROM deliveries WHERE batch_id=? AND status='pending'", (row["batch_id"],)
                ).fetchone()[0]
                if row["queued_count"] and not pending:
                    self._schedule_batch_wake(db, **dict(row), owner=self.owner_user_id, now=now,
                                              fallback_delay_seconds=self.fallback_delay_seconds)
                else:
                    # Keep existing deliveries; live leases alone do not need a wake.
                    due = now + self.fallback_delay_seconds if row["queued_count"] else None
                    db.execute("INSERT INTO wake_log(batch_id,event_delivery_count,fallback_due_at,updated_at) "
                               "VALUES (?,?,?,?)", (row["batch_id"], pending, due, now))

        # executescript commits any prior transaction. BEGIN inside it also guards
        # table_info + ALTER across simultaneous starts, after the WAL pragma.
        await self.run(setup, write=False)

    # --- Internal helpers (run inside active DB transaction) ---

    def _schedule_batch_wake(
        self,
        db: sqlite3.Connection,
        *,
        batch_id: str,
        title: str,
        channel: str,
        queued_count: int,
        owner: str,
        fallback_delay_seconds: int,
        now: float,
        is_recovery: bool = False,
        idle_subscription: str | None = None,
        defer_subs: set[str] | None = None,
    ) -> tuple[int, float | None]:
        """Enqueue MCP Event deliveries for active subscriptions and persist wake_log."""
        if batch_id.startswith(idle_radar.PREFIX):
            if is_recovery or idle_subscription is None:
                idle_radar.cancel_pending(db, batch_id, now)
                return 0, None
            subs = [{"subscription_id": idle_subscription}]
        else:
            db.execute(
                "DELETE FROM subscriptions WHERE expires_at IS NOT NULL AND expires_at <= ?",
                (now,),
            )
            subs = db.execute(
                "SELECT subscription_id FROM subscriptions "
                "WHERE event_name=? AND owner=? AND channel=? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (EVENT_NAME, owner, channel, now),
            ).fetchall()

        if is_recovery:
            # Recovery may encounter an old writer that never inserted wake_log.
            db.execute("INSERT OR IGNORE INTO wake_log(batch_id,wake_epoch,updated_at) VALUES (?,0,?)",
                       (batch_id, now))
            # Supersede unsent retries from the previous generation.
            db.execute("UPDATE deliveries SET status='cancelled', updated_at=? "
                       "WHERE batch_id=? AND status='pending'", (now, batch_id))
        event_id = f"evt_{secrets.token_hex(12)}"
        event_payload = {
            "eventId": event_id,
            "name": EVENT_NAME,
            "timestamp": iso8601(now),
            "cursor": None,
            "data": {
                "batch_id": batch_id,
                "title": title,
                "channel": channel,
                "queued_count": queued_count,
                "created_at": iso8601(now),
            },
        }
        payload_json = json.dumps(event_payload, ensure_ascii=False, separators=(",", ":"))
        epoch = 1
        if is_recovery:
            epoch = db.execute("SELECT wake_epoch+1 FROM wake_log WHERE batch_id=?", (batch_id,)).fetchone()[0]
        for sub in subs:
            delivery_id = f"dlv_{secrets.token_hex(10)}"
            backup = defer_subs is not None and sub["subscription_id"] in defer_subs
            db.execute(
                "INSERT INTO deliveries(delivery_id,subscription_id,batch_id,event_name,payload_json,status,"
                "attempts,next_attempt_at,created_at,updated_at,wake_epoch,slot_signal) "
                "VALUES (?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?, ?, ?)",
                (delivery_id, sub["subscription_id"], batch_id, EVENT_NAME, payload_json,
                 now + 10 if backup else now, now, now, epoch, "backup" if backup else None),
            )

        fallback_due_at = None if idle_subscription else (now + fallback_delay_seconds if subs else now)
        event_attempted_at: float | None = now if subs else None
        if not is_recovery:
            db.execute(
                "INSERT INTO wake_log ("
                "batch_id, wake_epoch, event_attempted_at, event_delivery_count, "
                "event_delivered_at, fallback_due_at, smtp_sent_at, smtp_sent_epoch, "
                "smtp_attempts, last_error, updated_at"
                ") VALUES (?, 1, ?, ?, NULL, ?, NULL, 0, 0, NULL, ?)",
                (batch_id, event_attempted_at, len(subs), fallback_due_at, now),
            )
        else:
            db.execute(
                "UPDATE wake_log SET slot_blocked=0, wake_epoch=wake_epoch+1, event_attempted_at=?, "
                "event_delivery_count=event_delivery_count+?, fallback_due_at=?, "
                "smtp_attempts=0, last_error=NULL, updated_at=? WHERE batch_id=?",
                (event_attempted_at, len(subs), fallback_due_at, now, batch_id),
            )
        return len(subs), fallback_due_at

    def _recover_expired_leases(self, db: _QueueConnection, now: float) -> list[str]:
        rows = db.execute(
            "SELECT task_id, batch_id, attempt, max_attempts, claim_token, lease_until, deadline_at "
            "FROM tasks "
            "WHERE status IN ('claimed', 'running') AND lease_until IS NOT NULL AND lease_until <= ?",
            (now,),
        ).fetchall()
        affected_batches: set[str] = set()
        requeued_batches: set[str] = set()
        for row in rows:
            affected_batches.add(row["batch_id"])
            if row["attempt"] >= row["max_attempts"] or row["batch_id"].startswith(idle_radar.PREFIX):
                db.execute(
                    "UPDATE tasks SET status='failed', error='lease_expired_max_attempts', "
                    "claim_token=NULL, claimed_by=NULL, lease_until=NULL, "
                    "last_claim_token=NULL, grace_until=NULL, updated_at=? "
                    "WHERE task_id=?",
                    (now, row["task_id"]),
                )
            else:
                requeued_batches.add(row["batch_id"])
                # If enabled, remember the expired token briefly so a result finished just after
                # expiry is not lost. Never when the absolute deadline itself was reached.
                grace_token: str | None = None
                grace_until: float | None = None
                if (
                    self.features.late_submit_grace_seconds > 0
                    and row["claim_token"]
                    and (row["deadline_at"] is None or now < row["deadline_at"])
                ):
                    cap = row["lease_until"] + self.features.late_submit_grace_seconds
                    if row["deadline_at"] is not None:
                        cap = min(cap, row["deadline_at"])
                    if now < cap:
                        grace_token, grace_until = row["claim_token"], cap
                db.execute(
                    "UPDATE tasks SET status='queued', "
                    "claim_token=NULL, claimed_by=NULL, lease_until=NULL, updated_at=?, "
                    "last_claim_token=?, grace_until=? "
                    "WHERE task_id=?",
                    (now, grace_token, grace_until, row["task_id"]),
                )
        if affected_batches:
            db.snapshot_dirty = True
        for batch_id in affected_batches:
            self._recompute_batch_status(db, batch_id, now)
        # Re-wake batches whose expired leases returned tasks to `queued`.
        for batch_id in sorted(requeued_batches):
            batch = db.execute(
                "SELECT title, channel, status FROM batches WHERE batch_id=?",
                (batch_id,),
            ).fetchone()
            if batch is None or batch["status"] == "cancelled":
                continue
            queued_count = db.execute(
                "SELECT count(*) FROM tasks WHERE batch_id=? AND status='queued'",
                (batch_id,),
            ).fetchone()[0]
            if queued_count > 0:
                self._schedule_batch_wake(
                    db,
                    batch_id=batch_id,
                    title=batch["title"],
                    channel=batch["channel"],
                    queued_count=queued_count,
                    owner=self.owner_user_id,
                    fallback_delay_seconds=self.fallback_delay_seconds,
                    now=now,
                    is_recovery=True,
                )
        return sorted(affected_batches)

    def _recompute_batch_status(self, db: sqlite3.Connection, batch_id: str, now: float) -> str:
        batch = db.execute("SELECT status FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
        if batch is None:
            return "cancelled"
        if batch["status"] == "cancelled":
            return "cancelled"
        rows = db.execute("SELECT status FROM tasks WHERE batch_id=?", (batch_id,)).fetchall()
        statuses = [r["status"] for r in rows]
        if not statuses:
            new_status = "completed"
        elif any(s in ("claimed", "running") for s in statuses):
            new_status = "active"
        elif any(s == "queued" for s in statuses):
            new_status = "queued"
        elif all(s == "cancelled" for s in statuses):
            new_status = "cancelled"
        elif any(s == "failed" for s in statuses):
            new_status = "failed"
        else:
            new_status = "completed"
        db.execute(
            "UPDATE batches SET status=?, updated_at=? WHERE batch_id=?",
            (new_status, now, batch_id),
        )
        return new_status

    def _serialize_task(
        self, row: sqlite3.Row, *, include_claim_token: bool = False
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "task_id": row["task_id"],
            "batch_id": row["batch_id"],
            "seq": row["seq"],
            "title": row["title"],
            "prompt": row["prompt"],
            "skill_names": json.loads(row["skill_names_json"]),
            "context_refs": json.loads(row["context_refs_json"]),
            "status": row["status"],
            "claimed_by": row["claimed_by"],
            "lease_until": iso8601(row["lease_until"]) if row["lease_until"] else None,
            "attempt": row["attempt"],
            "max_attempts": row["max_attempts"],
            "result": json.loads(row["result_json"]) if row["result_json"] is not None else None,
            "sources": json.loads(row["sources_json"]) if row["sources_json"] is not None else [],
            "unverified": (
                json.loads(row["unverified_json"]) if row["unverified_json"] is not None else []
            ),
            "error": row["error"],
            "persistent": {
                "requested": bool(row["persistent_requested"]),
                # Self-reported by Cloud Dot; "unknown" means it never reported.
                "reported": row["reported_mode"] or "unknown",
                "reported_at": iso8601(row["reported_at"]) if row["reported_at"] else None,
            },
            "deadline_at": iso8601(row["deadline_at"]) if row["deadline_at"] else None,
            "created_at": iso8601(row["created_at"]),
            "updated_at": iso8601(row["updated_at"]),
        }
        if include_claim_token:
            out["claim_token"] = row["claim_token"]
        return out

    @staticmethod
    def _latest_progress(db: sqlite3.Connection, batch_id: str | None = None) -> dict[str, dict[str, Any]]:
        """One latest note per visible task; never expose claim tokens."""
        task_filter, args = ("WHERE batch_id=?", (batch_id,)) if batch_id else (
            "ORDER BY created_at DESC, seq ASC LIMIT 200", (),
        )
        return {
            row["task_id"]: {"message": row["message"], "created_at": iso8601(row["created_at"])}
            for row in db.execute(
                "SELECT p.task_id, p.message, p.created_at FROM (SELECT task_id FROM tasks "
                f"{task_filter}) AS visible JOIN task_progress p ON p.id=("
                "SELECT id FROM task_progress WHERE task_id=visible.task_id ORDER BY id DESC LIMIT 1)",
                args,
            )
        }

    def _write_snapshot_sync(self) -> None:
        # Read committed data under WAL. Serialization and disk I/O never hold the write lock.
        path = self.state_snapshot_path
        if path is None:
            return
        with self._snapshot_lock:
            self._write_snapshot_to(path)

    def _write_snapshot_to(self, path: Path) -> None:
        try:
            with closing(self._connect()) as db, db:
                db.execute("BEGIN")
                batches = [
                    {
                        "batch_id": r["batch_id"],
                        "title": r["title"],
                        "channel": r["channel"],
                        "status": r["status"],
                        "created_at": iso8601(r["created_at"]),
                        "updated_at": iso8601(r["updated_at"]),
                    }
                    for r in db.execute(
                        "SELECT * FROM batches ORDER BY created_at DESC LIMIT 50"
                    ).fetchall()
                ]
                tasks = [
                    self._serialize_task(r, include_claim_token=False)
                    for r in db.execute(
                        "SELECT * FROM tasks ORDER BY created_at DESC, seq ASC LIMIT 200"
                    ).fetchall()
                ]
                progress = self._latest_progress(db)
            for task in tasks:
                if task["task_id"] in progress:
                    task["latest_progress"] = progress[task["task_id"]]
            payload = {
                "generated_at": iso8601(),
                "batches": batches,
                "tasks": tasks,
            }
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(path.parent),
                prefix=".state-",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(payload, fh, ensure_ascii=False, indent=2)
                os.replace(tmp_name, path)
            except OSError:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Best-effort state.json snapshot write failed: %s", exc)

    async def _write_and_snapshot(self, op: Callable[[sqlite3.Connection], _T]) -> _T:
        def write(db: _QueueConnection) -> _T:
            db.snapshot_dirty = True
            return op(db)

        return await self.run(write)

    # --- Subscriptions (MCP Events) ---

    async def get_revoke_epoch(self) -> int:
        def op(db: sqlite3.Connection) -> int:
            row = db.execute("SELECT value FROM bridge_meta WHERE key='revoke_epoch'").fetchone()
            return int(row["value"]) if row else 0

        return await self.run(op, write=False)

    async def get_subscription_secret(
        self, subscription_id: str, owner: str
    ) -> dict[str, Any] | None:
        now = time.time()

        def op(db: sqlite3.Connection) -> dict[str, Any] | None:
            row = db.execute(
                "SELECT * FROM subscriptions WHERE subscription_id=? AND owner=? "
                "AND (expires_at IS NULL OR expires_at > ?)",
                (subscription_id, owner, now),
            ).fetchone()
            if row is None:
                return None
            return {
                "subscription_id": row["subscription_id"],
                "secret": self._decrypt(row["secret_enc"]),
                "old_secret": (
                    self._decrypt(row["old_secret_enc"])
                    if row["old_secret_until"] and row["old_secret_until"] > now
                    else None
                ),
                "verified_at": row["verified_at"],
                "updated_at": row["updated_at"],
            }

        return await self.run(op, write=False)

    async def upsert_subscription(
        self,
        *,
        subscription_id: str,
        event_name: str,
        owner: str,
        grant_id: str | None = None,
        channel: str,
        delivery_url: str,
        secret: str,
        expires_at: float,
        verified_at: float,
        expected_revoke_epoch: int,
    ) -> dict[str, Any]:
        now = time.time()

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            meta_row = db.execute(
                "SELECT value FROM bridge_meta WHERE key='revoke_epoch'"
            ).fetchone()
            current_epoch = int(meta_row["value"]) if meta_row else 0
            if current_epoch != expected_revoke_epoch:
                raise BridgeError(
                    "revoked_during_subscribe",
                    "OAuth authorization was revoked while subscription verification was in flight.",
                    409,
                )
            db.execute("DELETE FROM subscriptions WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
            existing = db.execute(
                "SELECT * FROM subscriptions WHERE subscription_id=?",
                (subscription_id,),
            ).fetchone()
            if existing is not None:
                prev_secret = self._decrypt(existing["secret_enc"])
                if prev_secret != secret:
                    old_secret_enc = existing["secret_enc"]
                    old_secret_until: float | None = now + 300.0
                elif existing["old_secret_until"] and existing["old_secret_until"] > now:
                    old_secret_enc = existing["old_secret_enc"]
                    old_secret_until = existing["old_secret_until"]
                else:
                    old_secret_enc = None
                    old_secret_until = None
                db.execute(
                    "UPDATE subscriptions SET grant_id=COALESCE(?, grant_id), "
                    "secret_enc=?, old_secret_enc=?, old_secret_until=?, "
                    "verified_at=?, expires_at=?, updated_at=? WHERE subscription_id=?",
                    (
                        grant_id,
                        self._encrypt(secret),
                        old_secret_enc,
                        old_secret_until,
                        verified_at,
                        expires_at,
                        now,
                        subscription_id,
                    ),
                )
            else:
                db.execute(
                    "INSERT INTO subscriptions ("
                    "subscription_id, event_name, owner, grant_id, channel, delivery_url, "
                    "secret_enc, old_secret_enc, old_secret_until, verified_at, "
                    "expires_at, created_at, updated_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)",
                    (
                        subscription_id,
                        event_name,
                        owner,
                        grant_id,
                        channel,
                        delivery_url,
                        self._encrypt(secret),
                        verified_at,
                        expires_at,
                        now,
                        now,
                    ),
                )
            return {
                "id": subscription_id,
                "refreshBefore": iso8601(expires_at),
                "cursor": None,
                "truncated": False,
            }

        return await self.run(op, write=True)

    async def remove_subscription(
        self, *, event_name: str, owner: str, channel: str, delivery_url: str
    ) -> dict[str, Any]:
        def op(db: sqlite3.Connection) -> dict[str, Any]:
            cur = db.execute(
                "DELETE FROM subscriptions WHERE event_name=? AND owner=? AND channel=? AND delivery_url=?",
                (event_name, owner, channel, delivery_url),
            )
            return {"unsubscribed": cur.rowcount > 0}

        return await self.run(op, write=True)

    async def delete_subscription_by_id(self, subscription_id: str, owner: str) -> bool:
        def op(db: sqlite3.Connection) -> bool:
            cur = db.execute(
                "DELETE FROM subscriptions WHERE subscription_id=? AND owner=?",
                (subscription_id, owner),
            )
            return cur.rowcount > 0

        return await self.run(op, write=True)

    async def revoke_all_subscriptions(self, owner: str, *, grant_id: str | None = None) -> None:
        def op(db: sqlite3.Connection) -> None:
            meta_row = db.execute(
                "SELECT value FROM bridge_meta WHERE key='revoke_epoch'"
            ).fetchone()
            next_epoch = (int(meta_row["value"]) if meta_row else 0) + 1
            db.execute(
                "INSERT OR REPLACE INTO bridge_meta (key, value) VALUES ('revoke_epoch', ?)",
                (str(next_epoch),),
            )
            if grant_id is not None:
                db.execute(
                    "DELETE FROM subscriptions WHERE owner=? AND grant_id=?",
                    (owner, grant_id),
                )
            else:
                db.execute("DELETE FROM subscriptions WHERE owner=?", (owner,))

        await self.run(op, write=True)

    async def list_subscriptions(self, owner: str) -> list[dict[str, Any]]:
        now = time.time()

        def op(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT subscription_id, event_name, channel, delivery_url, expires_at, created_at, updated_at "
                "FROM subscriptions WHERE owner=? AND (expires_at IS NULL OR expires_at > ?) "
                "ORDER BY created_at DESC",
                (owner, now),
            ).fetchall()
            return [
                {
                    "subscription_id": r["subscription_id"],
                    "event_name": r["event_name"],
                    "channel": r["channel"],
                    "delivery_url": r["delivery_url"],
                    "expires_at": iso8601(r["expires_at"]) if r["expires_at"] else None,
                    "created_at": iso8601(r["created_at"]),
                    "updated_at": iso8601(r["updated_at"]),
                }
                for r in rows
            ]

        return await self.run(op, write=False)

    # --- Batches & Tasks ---

    def _reconcile_idle(self, db: _QueueConnection, now: float) -> str | None:
        before = db.total_changes
        bid = idle_radar.reconcile(db, now, self.idle_enabled, self.owner_user_id, EVENT_NAME)
        if db.total_changes != before:
            db.snapshot_dirty = True
        return bid

    async def try_idle_radar(self) -> str | None:
        def op(db: _QueueConnection) -> str | None:
            now = time.time()
            self._recover_expired_leases(db, now)
            self._reconcile_idle(db, now)
            if not self.idle_enabled:
                return None
            reservation = idle_radar.reserve(
                db, now, self.owner_user_id, EVENT_NAME,
                persistent_requested=self.features.persistent_mode,
            )
            if reservation is None:
                return None
            bid, title, subscription = reservation
            self._schedule_batch_wake(
                db, batch_id=bid, title=title, channel="default", queued_count=1,
                owner=self.owner_user_id, now=now, fallback_delay_seconds=self.fallback_delay_seconds,
                idle_subscription=subscription,
            )
            db.snapshot_dirty = True
            return bid

        return await self.run(op)

    async def create_batch(
        self,
        *,
        title: str,
        tasks: list[dict[str, Any]],
        channel: str = "default",
        instructions: str = "",
        metadata: dict[str, Any] | None = None,
        notify_paseo_agent_id: str | None = None,
        request_id: str | None = None,
        owner: str = "owner",
        fallback_delay_seconds: int = 120,
        persistent: bool | None = None,
    ) -> dict[str, Any]:
        if not tasks:
            raise BridgeError("empty_batch", "At least one task is required.", 422)
        if len(tasks) > 100:
            raise BridgeError("batch_too_large", "A batch may contain at most 100 tasks.", 422)
        try:
            clean_notify_id = normalize_paseo_agent_id(notify_paseo_agent_id)
        except (TypeError, ValueError) as exc:
            raise BridgeError("invalid_notify_agent_id", str(exc), 422) from None
        persistent_default = self.pilot.persistent_default if self.pilot is not None else True
        persistent_requested = self.features.persistent_mode and (
            persistent_default if persistent is None else persistent
        )
        batch_id = f"bat_{secrets.token_hex(8)}"
        tasks = [
            {
                "title": t["title"],
                "prompt": t["prompt"],
                "skill_names": t.get("skill_names", []),
                "context_refs": t.get("context_refs", []),
                "max_attempts": max(1, min(int(t.get("max_attempts", 3)), 10)),
            }
            for t in tasks
        ]
        if request_id is not None:
            if not isinstance(request_id, str) or not 1 <= len(request_id.strip()) <= 128:
                raise BridgeError("invalid_request_id", "Expected 1-128 nonblank characters.", 422)
            request_id = request_id.strip()
            request_input = {
                "owner": owner, "title": title, "channel": channel, "instructions": instructions,
                "metadata": metadata or {}, "notify_paseo_agent_id": clean_notify_id, "tasks": tasks,
            }
            # Omitted retains the pre-Persistent main hash; explicit choices must
            # match exactly, regardless of the current default or feature switch.
            input_hash = _canonical_hash(
                request_input if persistent is None else {**request_input, "persistent_option": persistent}
            )

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            if request_id is not None:
                prior = db.execute("SELECT * FROM batch_requests WHERE request_id=?", (request_id,)).fetchone()
                if prior is not None:
                    if prior["input_hash"] != input_hash:
                        raise BridgeError("request_id_conflict", "request_id already used for different input.", 409)
                    return json.loads(prior["response_json"])
            # Foreground work and withdrawal of any unclaimed radar commit together.
            idle_radar.reconcile(db, now, False, self.owner_user_id, EVENT_NAME)
            db.execute("DELETE FROM subscriptions WHERE expires_at IS NOT NULL AND expires_at <= ?", (now,))
            db.execute(
                "INSERT INTO batches ("
                "batch_id, title, channel, instructions, status, metadata_json, "
                "notify_paseo_agent_id, notify_status, notified_at, notify_error, "
                "created_at, updated_at"
                ") VALUES (?, ?, ?, ?, 'queued', ?, ?, ?, NULL, NULL, ?, ?)",
                (
                    batch_id,
                    title,
                    channel,
                    instructions,
                    json.dumps(metadata or {}, ensure_ascii=False),
                    clean_notify_id,
                    "pending" if clean_notify_id else None,
                    now,
                    now,
                ),
            )
            created_tasks: list[dict[str, Any]] = []
            for seq, item in enumerate(tasks, start=1):
                task_id = f"tsk_{secrets.token_hex(8)}"
                db.execute(
                    "INSERT INTO tasks ("
                    "task_id, batch_id, seq, title, prompt, skill_names_json, context_refs_json, "
                    "status, attempt, max_attempts, created_at, updated_at, persistent_requested"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?)",
                    (
                        task_id,
                        batch_id,
                        seq,
                        item["title"],
                        item["prompt"],
                        json.dumps(item["skill_names"], ensure_ascii=False),
                        json.dumps(item["context_refs"], ensure_ascii=False),
                        item["max_attempts"],
                        now,
                        now,
                        1 if persistent_requested else 0,
                    ),
                )
                row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                created_tasks.append(self._serialize_task(row))

            sub_count, fallback_due_at = self._schedule_batch_wake(
                db,
                batch_id=batch_id,
                title=title,
                channel=channel,
                queued_count=len(created_tasks),
                owner=owner,
                fallback_delay_seconds=fallback_delay_seconds,
                now=now,
                is_recovery=False,
            )
            response = {
                "batch_id": batch_id,
                "title": title,
                "channel": channel,
                "instructions": instructions,
                "notify_paseo_agent_id": clean_notify_id,
                "persistent_requested": persistent_requested,
                "status": "queued",
                "task_count": len(created_tasks),
                "event_subscriptions": sub_count,
                "fallback_due_at": iso8601(fallback_due_at),
                "tasks": created_tasks,
            }
            if request_id is not None:
                response["request_id"] = request_id
                db.execute(
                    "INSERT INTO batch_requests(request_id, input_hash, batch_id, response_json) VALUES (?, ?, ?, ?)",
                    (request_id, input_hash, batch_id, json.dumps(response, ensure_ascii=False)),
                )
            return response

        return await self._write_and_snapshot(op)

    def _claimed_view(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
        """Serialize a claimed task with its token, batch context, and resume checkpoint."""
        batch_row = db.execute(
            "SELECT title, instructions FROM batches WHERE batch_id=?", (row["batch_id"],)
        ).fetchone()
        serialized = self._serialize_task(row, include_claim_token=True)
        if not self.features.persistent_mode:
            serialized["persistent"]["requested"] = False
        serialized["batch_title"] = batch_row["title"] if batch_row else ""
        serialized["batch_instructions"] = batch_row["instructions"] if batch_row else ""
        checkpoint = self._checkpoint_for(db, row)
        if checkpoint is not None:
            serialized["resume_checkpoint"] = checkpoint
        return serialized

    def _checkpoint_for(self, db: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any] | None:
        """Latest progress note from an earlier claim of this task."""
        if not self.features.checkpoint_resume:
            return None
        prev = db.execute(
            "SELECT message, created_at FROM task_progress "
            "WHERE task_id=? AND claim_token != ? ORDER BY id DESC LIMIT 1",
            (row["task_id"], row["claim_token"] or ""),
        ).fetchone()
        if prev is None:
            return None
        notes = db.execute(
            "SELECT count(*) FROM task_progress WHERE task_id=? AND claim_token != ?",
            (row["task_id"], row["claim_token"] or ""),
        ).fetchone()[0]
        return {
            "message": prev["message"],
            "recorded_at": iso8601(prev["created_at"]),
            "earlier_progress_notes": notes,
            "note": (
                "Latest progress note from a previous attempt of this task. "
                "Reuse it as a starting point, but re-verify anything you rely on."
            ),
        }

    def _lease_after(
        self, row: sqlite3.Row, now: float, requested: int | None, *, use_claim_duration: bool = False
    ) -> float:
        """New lease end: pilot caps it at the per-attempt absolute deadline."""
        base = requested
        if base is None and (self.pilot is not None or use_claim_duration):
            base = row["lease_seconds"]
        if base is None:
            base = self.default_lease_seconds
        lease = now + base
        if row["deadline_at"] is not None:
            lease = min(lease, row["deadline_at"])
        return lease

    @staticmethod
    def _apply_dot_mode(db: sqlite3.Connection, task_id: str, mode: str | None, now: float) -> None:
        if mode is not None:
            db.execute(
                "UPDATE tasks SET reported_mode=?, reported_at=? WHERE task_id=?",
                (mode, now, task_id),
            )

    async def claim_tasks(
        self,
        *,
        worker_id: str,
        limit: int = 6,
        batch_id: str | None = None,
        channel: str | None = None,
        lease_seconds: int | None = None,
        claim_request_id: str | None = None,
        dot_mode: str | None = None,
        grant_id: str | None = None,
    ) -> dict[str, Any]:
        mode = _clean_dot_mode(dot_mode) if self.features.persistent_mode else None
        req_id: str | None = None
        if self.features.claim_replay and claim_request_id is not None:
            if not isinstance(claim_request_id, str) or not (
                1 <= len(claim_request_id.strip()) <= MAX_CLAIM_REQUEST_ID_LEN
            ):
                raise BridgeError("invalid_claim_request_id", "Expected 1-128 nonblank characters.", 422)
            req_id = claim_request_id.strip()
        # grant_id is supplied only by the authenticated MCP adapter, never tool input.
        scope = f"oauth:{grant_id}" if grant_id is not None else "local"
        request_hash = _canonical_hash(
            {"worker_id": worker_id, "limit": limit, "batch_id": batch_id,
             "channel": channel, "lease_seconds": lease_seconds}
        ) if req_id is not None else None
        req_limit = max(1, min(limit, 6, self.max_active_tasks))
        lease_sec = self.default_lease_seconds if lease_seconds is None else max(30, min(lease_seconds, 7200))

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            self._recover_expired_leases(db, now)
            # Recheck the whole queue before narrowing the claim or replay view.
            # With the write lock held, the sole remaining radar (if any) is eligible.
            idle_bid = self._reconcile_idle(db, now)
            active_count = db.execute(
                "SELECT count(*) FROM tasks WHERE status IN ('claimed', 'running') "
                "AND lease_until IS NOT NULL AND lease_until > ?",
                (now,),
            ).fetchone()[0]
            available_slots = max(0, self.max_active_tasks - active_count)
            to_claim = min(req_limit, available_slots)
            where = ["t.status='queued'", "b.status != 'cancelled'"]
            params: list[Any] = []
            if batch_id is not None:
                where.append("t.batch_id=?")
                params.append(batch_id)
            if channel is not None:
                where.append("b.channel=?")
                params.append(channel)
            filter_params = list(params)

            def response(claimed: list[dict[str, Any]], *, replayed: bool = False) -> dict[str, Any]:
                active = active_count if replayed else active_count + len(claimed)
                slots = max(0, self.max_active_tasks - active)
                remaining = db.execute(
                    "SELECT count(*) FROM tasks t JOIN batches b ON b.batch_id=t.batch_id "
                    f"WHERE {' AND '.join(where)}", filter_params,
                ).fetchone()[0]
                out: dict[str, Any] = {
                    "claimed": claimed, "active_tasks": active, "max_active_tasks": self.max_active_tasks,
                    "available_slots": slots, "queued_remaining": remaining,
                }
                if replayed:
                    out["replayed"] = True
                if remaining and slots:
                    out["next_claim_limit"] = min(6, slots, remaining)
                return out

            def record(claimed: list[dict[str, Any]]) -> None:
                if req_id is not None:
                    db.execute(
                        "INSERT INTO claim_replays(scope, request_id, input_hash, claims_json, created_at) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (scope, req_id, request_hash,
                         json.dumps([[c["task_id"], c["claim_token"]] for c in claimed]), now),
                    )

            if req_id is not None:
                db.execute("DELETE FROM claim_replays WHERE created_at < ?",
                           (now - CLAIM_REQUEST_RETENTION_SECONDS,))
                prior = db.execute(
                    "SELECT input_hash, claims_json FROM claim_replays WHERE scope=? AND request_id=?",
                    (scope, req_id),
                ).fetchone()
                if prior is not None:
                    if prior["input_hash"] != request_hash:
                        raise BridgeError("claim_request_conflict", "claim_request_id was used for a different request.", 409)
                    live: list[dict[str, Any]] = []
                    for task_id, token in json.loads(prior["claims_json"]):
                        row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
                        if (
                            row is not None and row["status"] in ("claimed", "running")
                            and row["claim_token"] and secrets.compare_digest(row["claim_token"], token)
                            and row["lease_until"] is not None and row["lease_until"] > now
                        ):
                            live.append(self._claimed_view(db, row))
                    return response(live, replayed=True)

            def mark_waiters(marker: int) -> None:
                # 1: a denied claim parks delivery. 2: a successful claim filled
                # the pool; keep the original event eligible until a slot opens.
                db.execute(
                    "UPDATE wake_log SET slot_blocked=? WHERE batch_id IN ("
                    "SELECT t.batch_id FROM tasks t JOIN batches b ON b.batch_id=t.batch_id "
                    f"WHERE {' AND '.join(where)}) AND (slot_blocked=0 OR ?=1)",
                    (marker, *filter_params, marker),
                )

            if to_claim == 0:
                mark_waiters(1)
                record([])
                return response([])

            params.append(to_claim)
            rows = db.execute(
                f"SELECT t.* FROM tasks t JOIN batches b ON b.batch_id = t.batch_id "
                f"WHERE {' AND '.join(where)} "
                f"ORDER BY t.created_at ASC, t.seq ASC LIMIT ?",
                params,
            ).fetchall()

            claimed: list[dict[str, Any]] = []
            touched_batches: set[str] = set()
            deadline_at = (
                now + self.pilot.absolute_deadline_seconds if self.pilot is not None else None
            )
            if idle_bid is not None:
                deadline_at = now + idle_radar.RUN_LIMIT
            lease_until = now + lease_sec
            if deadline_at is not None:
                lease_until = min(lease_until, deadline_at)
            for row in rows:
                token = f"clm_{secrets.token_urlsafe(24)}"
                db.execute(
                    "UPDATE tasks SET status='claimed', claim_token=?, claimed_by=?, "
                    "lease_until=?, attempt=attempt+1, updated_at=?, lease_seconds=?, deadline_at=?, "
                    "last_claim_token=NULL, grace_until=NULL, reported_mode=?, reported_at=? "
                    "WHERE task_id=?",
                    (token, worker_id, lease_until, now, lease_sec, deadline_at,
                     mode, now if mode else None, row["task_id"]),
                )
                touched_batches.add(row["batch_id"])
                updated = db.execute("SELECT * FROM tasks WHERE task_id=?", (row["task_id"],)).fetchone()
                claimed.append(self._claimed_view(db, updated))

            record(claimed)

            for bid in touched_batches:
                self._recompute_batch_status(db, bid, now)
                db.execute("UPDATE wake_log SET slot_blocked=0 WHERE batch_id=?", (bid,))
                # If no queued tasks remain in this batch, cancel any pending fallback wake.
                remaining_queued = db.execute(
                    "SELECT count(*) FROM tasks WHERE batch_id=? AND status='queued'", (bid,)
                ).fetchone()[0]
                if remaining_queued == 0:
                    db.execute("UPDATE deliveries SET status='cancelled', updated_at=? "
                               "WHERE batch_id=? AND status='pending'", (now, bid))
                    db.execute(
                        "UPDATE wake_log SET fallback_due_at=NULL, updated_at=? WHERE batch_id=?",
                        (now, bid),
                    )

            if len(claimed) == available_slots:
                # A new full pool invalidates even another batch's in-flight
                # probe: its recipient could have observed this newer blockage.
                db.execute("UPDATE deliveries SET slot_signal=NULL WHERE slot_signal='probe'")
                # The client stops when slots hit zero. Include matching batches
                # beyond the LIMIT, not only those in touched_batches.
                mark_waiters(2)
            return response(claimed)

        return await self._write_and_snapshot(op)

    async def heartbeat(
        self,
        *,
        task_id: str,
        claim_token: str,
        lease_seconds: int | None = None,
        dot_mode: str | None = None,
    ) -> dict[str, Any]:
        mode = _clean_dot_mode(dot_mode) if self.features.persistent_mode else None
        lease_req = None if lease_seconds is None else max(30, min(lease_seconds, 7200))

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            self._recover_expired_leases(db, now)
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise BridgeError("not_found", f"Task not found: {task_id}", 404)
            if (
                row["status"] not in ("claimed", "running")
                or not row["claim_token"]
                or not secrets.compare_digest(row["claim_token"], claim_token)
                or row["lease_until"] is None
                or row["lease_until"] <= now
            ):
                raise BridgeError(
                    "stale_claim",
                    "Claim token is invalid, expired, or task is no longer active.",
                    409,
                )
            new_lease = self._lease_after(row, now, lease_req)
            db.execute(
                "UPDATE tasks SET status='running', lease_until=?, updated_at=? WHERE task_id=?",
                (new_lease, now, task_id),
            )
            self._apply_dot_mode(db, task_id, mode, now)
            return {
                "task_id": task_id,
                "status": "running",
                "lease_until": iso8601(new_lease),
            }

        return await self._write_and_snapshot(op)

    async def report_progress(
        self,
        *,
        task_id: str,
        claim_token: str,
        message: str,
        idempotency_key: str,
        dot_mode: str | None = None,
    ) -> dict[str, Any]:
        mode = _clean_dot_mode(dot_mode) if self.features.persistent_mode else None

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            self._recover_expired_leases(db, now)
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise BridgeError("not_found", f"Task not found: {task_id}", 404)
            if (
                row["status"] not in ("claimed", "running")
                or not row["claim_token"]
                or not secrets.compare_digest(row["claim_token"], claim_token)
                or row["lease_until"] is None
                or row["lease_until"] <= now
            ):
                raise BridgeError(
                    "stale_claim",
                    "Claim token is invalid, expired, or task is no longer active.",
                    409,
                )
            existing = db.execute(
                "SELECT * FROM task_progress WHERE task_id=? AND idempotency_key=?",
                (task_id, idempotency_key),
            ).fetchone()
            if existing is not None:
                if existing["message"] == message and secrets.compare_digest(
                    existing["claim_token"], claim_token
                ):
                    return {
                        "task_id": task_id,
                        "idempotency_key": idempotency_key,
                        "deduplicated": True,
                        "created_at": iso8601(existing["created_at"]),
                    }
                raise BridgeError(
                    "idempotency_conflict",
                    "idempotency_key was already used with a different progress message.",
                    409,
                )
            db.execute(
                "INSERT INTO task_progress (task_id, claim_token, idempotency_key, message, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (task_id, claim_token, idempotency_key, message, now),
            )
            out: dict[str, Any] = {
                "task_id": task_id,
                "idempotency_key": idempotency_key,
                "deduplicated": False,
                "created_at": iso8601(now),
            }
            if self.features.progress_renews_lease:
                # Never shorten an existing lease; never pass the absolute deadline.
                renewed = max(row["lease_until"], self._lease_after(row, now, None, use_claim_duration=True))
                if row["deadline_at"] is not None:
                    renewed = min(renewed, row["deadline_at"])
                db.execute(
                    "UPDATE tasks SET status='running', lease_until=?, updated_at=? WHERE task_id=?",
                    (renewed, now, task_id),
                )
                out["lease_until"] = iso8601(renewed)
            else:
                db.execute(
                    "UPDATE tasks SET status='running', updated_at=? WHERE task_id=?",
                    (now, task_id),
                )
            self._apply_dot_mode(db, task_id, mode, now)
            return out

        return await self._write_and_snapshot(op)

    async def submit_result(
        self,
        *,
        task_id: str,
        claim_token: str,
        status: str,
        result: Any = None,
        sources: list[str] | None = None,
        unverified: list[str] | None = None,
        error: str | None = None,
        idempotency_key: str | None = None,
        dot_mode: str | None = None,
    ) -> dict[str, Any]:
        if status not in ("completed", "failed"):
            raise BridgeError("invalid_status", "status must be 'completed' or 'failed'.", 422)
        mode = _clean_dot_mode(dot_mode) if self.features.persistent_mode else None
        if mode is None and self.features.persistent_mode and isinstance(result, dict):
            legacy_mode = result.get("mode")
            if isinstance(legacy_mode, str) and legacy_mode.strip().lower() in DOT_MODES:
                mode = legacy_mode.strip().lower()
        sources_list = sources or []
        unverified_list = unverified or []
        payload_hash = _canonical_hash(
            {
                "status": status,
                "result": result,
                "sources": sources_list,
                "unverified": unverified_list,
                "error": error,
            }
        )

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            self._recover_expired_leases(db, now)
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise BridgeError("not_found", f"Task not found: {task_id}", 404)

            # Idempotent retry for an already-submitted result from the same claim_token.
            if row["status"] in ("completed", "failed"):
                token_matches = bool(
                    row["claim_token"] and secrets.compare_digest(row["claim_token"], claim_token)
                )
                key_matches = (
                    idempotency_key is None
                    or row["submit_idempotency_key"] == idempotency_key
                )
                if token_matches and key_matches and row["submit_hash"] == payload_hash:
                    out = self._serialize_task(row, include_claim_token=False)
                    out["deduplicated"] = True
                    return out
                raise BridgeError(
                    "already_submitted",
                    "Task already finalized; cannot overwrite with a different result or stale token.",
                    409,
                )

            late_grace = False
            if (
                row["status"] not in ("claimed", "running")
                or not row["claim_token"]
                or not secrets.compare_digest(row["claim_token"], claim_token)
                or row["lease_until"] is None
                or row["lease_until"] <= now
            ):
                # Optional grace: only the very last token of a just-expired claim that nobody
                # re-claimed yet. Cancelled, finally-failed, deadline-expired, and re-claimed
                # tasks never reach here with a usable last_claim_token.
                batch = db.execute(
                    "SELECT status FROM batches WHERE batch_id=?", (row["batch_id"],)
                ).fetchone()
                if not (
                    self.features.late_submit_grace_seconds > 0
                    and row["status"] == "queued"
                    and row["last_claim_token"]
                    and secrets.compare_digest(row["last_claim_token"], claim_token)
                    and row["grace_until"] is not None
                    and row["grace_until"] > now
                    and (row["deadline_at"] is None or now < row["deadline_at"])
                    and batch is not None
                    and batch["status"] != "cancelled"
                ):
                    raise BridgeError(
                        "stale_claim",
                        "Claim token is invalid, expired, or task was reassigned.",
                        409,
                    )
                late_grace = True

            db.execute(
                "UPDATE tasks SET status=?, result_json=?, sources_json=?, unverified_json=?, "
                "error=?, submit_hash=?, submit_idempotency_key=?, lease_until=NULL, updated_at=?, "
                "claim_token=CASE WHEN ? THEN last_claim_token ELSE claim_token END, "
                "last_claim_token=NULL, grace_until=NULL "
                "WHERE task_id=?",
                (
                    status,
                    json.dumps(result, ensure_ascii=False) if result is not None else None,
                    json.dumps(sources_list, ensure_ascii=False),
                    json.dumps(unverified_list, ensure_ascii=False),
                    error,
                    payload_hash,
                    idempotency_key,
                    now,
                    1 if late_grace else 0,
                    task_id,
                ),
            )
            self._apply_dot_mode(db, task_id, mode, now)
            batch_status = self._recompute_batch_status(db, row["batch_id"], now)
            updated = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            out = self._serialize_task(updated, include_claim_token=False)
            out["batch_status"] = batch_status
            out["deduplicated"] = False
            if late_grace:
                out["late_grace"] = True
            return out

        return await self._write_and_snapshot(op)

    async def batch_id_for_request(self, request_id: str) -> str | None:
        """Batch recorded for an idempotency request_id (None when unknown)."""

        def op(db: sqlite3.Connection) -> str | None:
            row = db.execute(
                "SELECT batch_id FROM batch_requests WHERE request_id=?", (request_id,)
            ).fetchone()
            return row["batch_id"] if row else None

        return await self.run(op, write=False)

    async def get_batch(self, batch_id: str) -> dict[str, Any]:

        await self._recover_expired_leases_if_needed(time.time())

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            db.execute("BEGIN")  # consistent batch/task/progress view without a writer lock
            batch = db.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
            if batch is None:
                raise BridgeError("not_found", f"Batch not found: {batch_id}", 404)
            tasks = [
                self._serialize_task(r, include_claim_token=False)
                for r in db.execute(
                    "SELECT * FROM tasks WHERE batch_id=? ORDER BY seq ASC", (batch_id,)
                ).fetchall()
            ]
            progress = self._latest_progress(db, batch_id)
            for task in tasks:
                if task["task_id"] in progress:
                    task["latest_progress"] = progress[task["task_id"]]
            wake = db.execute("SELECT * FROM wake_log WHERE batch_id=?", (batch_id,)).fetchone()
            counts: dict[str, int] = {}
            for t in tasks:
                counts[t["status"]] = counts.get(t["status"], 0) + 1
            return {
                "batch_id": batch["batch_id"],
                "title": batch["title"],
                "channel": batch["channel"],
                "instructions": batch["instructions"],
                "status": batch["status"],
                "metadata": json.loads(batch["metadata_json"]),
                "notify_paseo_agent_id": batch["notify_paseo_agent_id"],
                "persistent": {
                    "requested": any(t["persistent"]["requested"] for t in tasks),
                    "reported_counts": {
                        m: sum(1 for t in tasks if t["persistent"]["reported"] == m)
                        for m in ("persistent", "standard", "unknown")
                    },
                },
                "notify": {
                    "paseo_agent_id": batch["notify_paseo_agent_id"],
                    "status": batch["notify_status"],
                    "sent": batch["notified_at"] is not None,
                    "notified_at": iso8601(batch["notified_at"]) if batch["notified_at"] else None,
                    "error": batch["notify_error"],
                },
                "counts": counts,
                "created_at": iso8601(batch["created_at"]),
                "updated_at": iso8601(batch["updated_at"]),
                "wake": (
                    {
                        "event_delivery_count": wake["event_delivery_count"],
                        "event_delivered_at": (
                            iso8601(wake["event_delivered_at"]) if wake["event_delivered_at"] else None
                        ),
                        "fallback_due_at": (
                            iso8601(wake["fallback_due_at"]) if wake["fallback_due_at"] else None
                        ),
                        "smtp_sent_at": iso8601(wake["smtp_sent_at"]) if wake["smtp_sent_at"] else None,
                        "smtp_attempts": wake["smtp_attempts"],
                        "last_error": wake["last_error"],
                    }
                    if wake
                    else None
                ),
                "tasks": tasks,
            }

        return await self.run(op, write=False)

    def _has_expired_leases(self, db: sqlite3.Connection, now: float) -> bool:
        return (
            db.execute(
                "SELECT 1 FROM tasks WHERE status IN ('claimed', 'running') "
                "AND lease_until IS NOT NULL AND lease_until <= ? LIMIT 1",
                (now,),
            ).fetchone()
            is not None
        )

    async def _recover_expired_leases_if_needed(self, now: float) -> None:
        needs_write = await self.run(lambda db: self._has_expired_leases(db, now), write=False)
        if needs_write:
            await self.run(lambda db: self._recover_expired_leases(db, time.time()), write=True)

    async def list_batches(self, *, limit: int = 20) -> list[dict[str, Any]]:
        now = time.time()
        cap = max(1, min(limit, 100))
        await self._recover_expired_leases_if_needed(now)

        def op(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT * FROM batches ORDER BY created_at DESC LIMIT ?", (cap,)
            ).fetchall()
            result: list[dict[str, Any]] = []
            for b in rows:
                counts: dict[str, int] = {}
                for tr in db.execute(
                    "SELECT status, count(*) AS c FROM tasks WHERE batch_id=? GROUP BY status",
                    (b["batch_id"],),
                ).fetchall():
                    counts[tr["status"]] = tr["c"]
                result.append(
                    {
                        "batch_id": b["batch_id"],
                        "title": b["title"],
                        "channel": b["channel"],
                        "status": b["status"],
                        "notify_paseo_agent_id": b["notify_paseo_agent_id"],
                        "notify_sent": b["notified_at"] is not None,
                        "notify_status": b["notify_status"],
                        "counts": counts,
                        "created_at": iso8601(b["created_at"]),
                        "updated_at": iso8601(b["updated_at"]),
                    }
                )
            return result

        return await self.run(op, write=False)

    async def cancel_batch(self, batch_id: str) -> dict[str, Any]:

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            now = time.time()
            self._recover_expired_leases(db, now)
            batch = db.execute("SELECT * FROM batches WHERE batch_id=?", (batch_id,)).fetchone()
            if batch is None:
                raise BridgeError("not_found", f"Batch not found: {batch_id}", 404)
            if batch["status"] in ("completed", "failed"):
                return {
                    "batch_id": batch_id,
                    "status": batch["status"],
                    "cancelled": False,
                }
            if batch["status"] == "cancelled":
                return {
                    "batch_id": batch_id,
                    "status": "cancelled",
                    "cancelled": True,
                }
            db.execute(
                "UPDATE batches SET status='cancelled', updated_at=? WHERE batch_id=?",
                (now, batch_id),
            )
            db.execute(
                "UPDATE tasks SET status='cancelled', claim_token=NULL, claimed_by=NULL, "
                "lease_until=NULL, last_claim_token=NULL, grace_until=NULL, updated_at=? WHERE batch_id=? AND status IN ('queued', 'claimed', 'running')",
                (now, batch_id),
            )
            db.execute(
                "UPDATE deliveries SET status='cancelled', leased_until=NULL, updated_at=? "
                "WHERE batch_id=? AND status='pending'",
                (now, batch_id),
            )
            db.execute(
                "UPDATE wake_log SET fallback_due_at=NULL, updated_at=? WHERE batch_id=?",
                (now, batch_id),
            )
            db.execute("UPDATE wake_log SET slot_blocked=0 WHERE batch_id=?", (batch_id,))
            return {"batch_id": batch_id, "status": "cancelled", "cancelled": True}

        return await self._write_and_snapshot(op)

    async def get_task(self, task_id: str) -> dict[str, Any]:
        now = time.time()
        await self._recover_expired_leases_if_needed(now)

        def op(db: sqlite3.Connection) -> dict[str, Any]:
            row = db.execute("SELECT * FROM tasks WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise BridgeError("not_found", f"Task not found: {task_id}", 404)
            progress = [
                {
                    "idempotency_key": p["idempotency_key"],
                    "message": p["message"],
                    "created_at": iso8601(p["created_at"]),
                }
                for p in db.execute(
                    "SELECT * FROM task_progress WHERE task_id=? ORDER BY id ASC", (task_id,)
                ).fetchall()
            ]
            data = self._serialize_task(row, include_claim_token=False)
            data["progress"] = progress
            return data

        return await self.run(op, write=False)

    # --- Delivery & Wake-up queue primitives ---

    def _has_slot(self, db: sqlite3.Connection, now: float) -> bool:
        active = db.execute("SELECT count(*) FROM tasks WHERE status IN ('claimed','running') "
                            "AND lease_until > ?", (now,)).fetchone()[0]
        return active < self.max_active_tasks

    def _wake_slot_waiters(self, db: sqlite3.Connection, now: float) -> None:
        if not db.execute("SELECT 1 FROM wake_log WHERE slot_blocked!=0 LIMIT 1").fetchone():
            return
        if not self._has_slot(db, now):
            return
        # Never consume the marker just because an event is pending. Wait for
        # live leases (bounded by 30s); only soft waiters can try a fresh original.
        rows = db.execute(
            "SELECT b.batch_id, b.title, b.channel, count(*) AS queued_count "
            "FROM wake_log w JOIN batches b USING(batch_id) JOIN tasks t USING(batch_id) "
            "WHERE w.slot_blocked!=0 AND b.status!='cancelled' AND t.status='queued' "
            "AND NOT EXISTS (SELECT 1 FROM deliveries d JOIN subscriptions s USING(subscription_id) "
            "WHERE d.batch_id=w.batch_id AND d.wake_epoch=w.wake_epoch AND d.status='pending' "
            "AND (s.expires_at IS NULL OR s.expires_at>?) AND (d.leased_until>? OR "
            "(w.slot_blocked=2 AND d.leased_until IS NULL AND d.attempts=0 AND d.next_attempt_at<=?))) "
            "GROUP BY b.batch_id", (now, now, now),
        ).fetchall()
        for row in rows:
            # A pre-release event may have reached its recipient while full.
            # Try peers first; keep the late responder as a delayed backup.
            late = db.execute(
                "SELECT subscription_id FROM deliveries JOIN wake_log USING(batch_id,wake_epoch) "
                "WHERE batch_id=? AND slot_signal='late'", (row["batch_id"],),
            )
            self._schedule_batch_wake(
                db, **dict(row), owner=self.owner_user_id, now=now, is_recovery=True,
                fallback_delay_seconds=self.fallback_delay_seconds, defer_subs={r[0] for r in late},
            )

    async def claim_due_delivery(self) -> dict[str, Any] | None:
        def op(db: sqlite3.Connection) -> dict[str, Any] | None:
            now = time.time()
            self._recover_expired_leases(db, now)
            self._wake_slot_waiters(db, now)
            # Include old databases with stale deliveries for already claimed batches.
            db.execute(
                "UPDATE deliveries SET status='cancelled', leased_until=NULL, updated_at=? "
                "WHERE status='pending' AND ("
                "  batch_id IN (SELECT batch_id FROM batches WHERE status='cancelled') "
                "  OR NOT EXISTS (SELECT 1 FROM tasks t WHERE t.batch_id=deliveries.batch_id AND t.status='queued') "
                "  OR subscription_id IN ("
                "    SELECT subscription_id FROM subscriptions "
                "    WHERE expires_at IS NOT NULL AND expires_at <= ?"
                "  )"
                ")",
                (now, now),
            )
            row = db.execute(
                "SELECT d.*, w.slot_blocked, s.delivery_url, s.secret_enc, s.old_secret_enc, s.old_secret_until "
                "FROM deliveries d "
                "JOIN subscriptions s ON s.subscription_id = d.subscription_id "
                "JOIN batches b ON b.batch_id = d.batch_id "
                "JOIN wake_log w ON w.batch_id=d.batch_id AND w.wake_epoch=d.wake_epoch "
                "WHERE d.status='pending' AND b.status != 'cancelled' AND w.slot_blocked!=1 "
                "AND (s.expires_at IS NULL OR s.expires_at > ?) "
                "AND d.next_attempt_at <= ? "
                "AND (d.leased_until IS NULL OR d.leased_until <= ?) "
                "ORDER BY d.next_attempt_at ASC LIMIT 1",
                (now, now, now),
            ).fetchone()
            if row is None:
                return None
            # Do not scan foreground history on every poll while waiting for a
            # claim. Only a due radar event needs a check between minute ticks.
            if (row["batch_id"].startswith(idle_radar.PREFIX)
                    and self._reconcile_idle(db, now) != row["batch_id"]):
                return None
            # Persist the ordering under the writer lock. A retry of the same
            # webhook id may only acknowledge an earlier, pre-release delivery.
            probe = (row["slot_blocked"] == 2 and row["attempts"] == 0
                     and row["leased_until"] is None and self._has_slot(db, now))
            db.execute(
                "UPDATE deliveries SET leased_until=?, updated_at=?, slot_signal=? WHERE delivery_id=?",
                (now + 30.0, now, "probe" if probe else None, row["delivery_id"]),
            )
            old_secret = (
                self._decrypt(row["old_secret_enc"])
                if row["old_secret_until"] and row["old_secret_until"] > now
                else None
            )
            return {
                "delivery_id": row["delivery_id"],
                "subscription_id": row["subscription_id"],
                "batch_id": row["batch_id"],
                "event_name": row["event_name"],
                "payload": json.loads(row["payload_json"]),
                "attempts": row["attempts"],
                "delivery_url": row["delivery_url"],
                "secret": self._decrypt(row["secret_enc"]),
                "old_secret": old_secret,
            }

        return await self.run(op, write=True)

    async def idle_delivery_current(self, delivery: dict[str, Any]) -> bool:
        # Recheck the leased target as well as the queue after leaving the lease transaction.
        def op(db: _QueueConnection) -> bool:
            now = time.time()
            bid = delivery["batch_id"]
            if self._reconcile_idle(db, now) != bid:
                return False
            return db.execute(
                "SELECT 1 FROM deliveries d JOIN subscriptions s USING(subscription_id) "
                "JOIN wake_log w USING(batch_id,wake_epoch) WHERE d.batch_id=? AND d.delivery_id=? "
                "AND d.subscription_id=? AND s.delivery_url=? AND d.status='pending' AND d.leased_until>?",
                (bid, delivery["delivery_id"], delivery["subscription_id"], delivery["delivery_url"], now),
            ).fetchone() is not None

        return await self.run(op)

    async def mark_delivery_result(
        self,
        *,
        delivery_id: str,
        batch_id: str,
        success: bool,
        attempts: int,
        error: str | None = None,
        retry_delay: float | None = None,
        drop_subscription_id: str | None = None,
    ) -> None:
        def op(db: sqlite3.Connection) -> None:
            now = time.time()
            current = db.execute(
                "SELECT d.wake_epoch, d.slot_signal, w.slot_blocked "
                "FROM deliveries d JOIN wake_log w USING(batch_id,wake_epoch) "
                "WHERE d.delivery_id=? AND d.batch_id=? AND d.status='pending'",
                (delivery_id, batch_id),
            ).fetchone()
            if current is None:
                return
            if batch_id.startswith(idle_radar.PREFIX) and not success:
                # Preserve a diagnostic without exception text, URLs or response bodies.
                summary = error if re.fullmatch(r"HTTP [1-5][0-9]{2}", error or "") else "webhook failed"
                db.execute(
                    "UPDATE deliveries SET status='failed', attempts=?, last_error=?, leased_until=NULL, "
                    "updated_at=? WHERE delivery_id=?", (attempts, summary, now, delivery_id),
                )
                db.execute("UPDATE wake_log SET last_error=? WHERE batch_id=?", (summary, batch_id))
                idle_radar.cancel_pending(db, batch_id, now)
                db.snapshot_dirty = True
                return
            if drop_subscription_id:
                db.execute("DELETE FROM subscriptions WHERE subscription_id=?", (drop_subscription_id,))
            if success:
                released = current["slot_blocked"] != 0 and self._has_slot(db, now)
                covered = (released and current["slot_blocked"] == 2
                           and current["slot_signal"] == "probe")
                db.execute(
                    "UPDATE deliveries SET status='delivered', attempts=?, leased_until=NULL, "
                    "last_error=NULL, updated_at=?, slot_signal=? WHERE delivery_id=?",
                    (attempts, now, "late" if released and not covered else None, delivery_id),
                )
                db.execute(
                    "UPDATE wake_log SET event_delivered_at=COALESCE(event_delivered_at, ?), updated_at=?, "
                    "slot_blocked=CASE WHEN ? THEN 0 ELSE slot_blocked END WHERE batch_id=?",
                    (now, now, covered, batch_id),
                )
                db.execute(
                    "UPDATE deliveries SET status='cancelled', updated_at=? WHERE batch_id=? "
                    "AND wake_epoch=? AND slot_signal='backup' AND status='pending'",
                    (now, batch_id, current["wake_epoch"]),
                )
            elif retry_delay is not None:
                db.execute(
                    "UPDATE deliveries SET attempts=?, next_attempt_at=?, leased_until=NULL, "
                    "last_error=?, updated_at=? WHERE delivery_id=?",
                    (attempts, now + retry_delay, error, now, delivery_id),
                )
            else:
                db.execute(
                    "UPDATE deliveries SET status='failed', attempts=?, leased_until=NULL, "
                    "last_error=?, updated_at=? WHERE delivery_id=?",
                    (attempts, error, now, delivery_id),
                )
                # If all deliveries for this batch failed and none delivered, pull SMTP fallback forward now.
                alive = db.execute(
                    "SELECT count(*) FROM deliveries WHERE batch_id=? AND wake_epoch=? "
                    "AND status IN ('pending', 'delivered')",
                    (batch_id, current["wake_epoch"]),
                ).fetchone()[0]
                if alive == 0:
                    db.execute(
                        "UPDATE wake_log SET fallback_due_at=MIN(fallback_due_at, ?), "
                        "last_error=?, updated_at=? WHERE batch_id=? AND smtp_sent_epoch < wake_epoch",
                        (now, error, now, batch_id),
                    )

        await self.run(op, write=True)

    async def claim_due_smtp_fallback(self, *, cooldown_seconds: int) -> dict[str, Any] | None:
        """Select at most one due batch for SMTP fallback, respecting cooldown postponement."""
        def op(db: sqlite3.Connection) -> dict[str, Any] | None:
            now = time.time()
            self._recover_expired_leases(db, now)
            self._wake_slot_waiters(db, now)
            rows = db.execute(
                "SELECT w.*, b.title, b.channel, b.status AS batch_status "
                "FROM wake_log w JOIN batches b ON b.batch_id = w.batch_id "
                "WHERE w.slot_blocked=0 AND w.smtp_sent_epoch < w.wake_epoch AND w.fallback_due_at IS NOT NULL "
                "AND w.fallback_due_at <= ? AND w.batch_id NOT GLOB ? "
                "ORDER BY w.fallback_due_at ASC",
                (now, idle_radar.PATTERN),
            ).fetchall()
            if not rows:
                return None

            last_sent_row = db.execute("SELECT MAX(smtp_sent_at) AS last_sent FROM wake_log").fetchone()
            last_sent = last_sent_row["last_sent"] if last_sent_row else None

            for row in rows:
                batch_id = row["batch_id"]
                queued_count = db.execute(
                    "SELECT count(*) FROM tasks WHERE batch_id=? AND status='queued'",
                    (batch_id,),
                ).fetchone()[0]
                if row["batch_status"] == "cancelled" or queued_count == 0:
                    db.execute(
                        "UPDATE wake_log SET fallback_due_at=NULL, updated_at=? WHERE batch_id=?",
                        (now, batch_id),
                    )
                    continue

                if last_sent is not None and (now - last_sent) < cooldown_seconds:
                    postponed = last_sent + cooldown_seconds
                    db.execute(
                        "UPDATE wake_log SET fallback_due_at=?, updated_at=? WHERE batch_id=?",
                        (postponed, now, batch_id),
                    )
                    return None

                # Clear fallback_due_at while sending so a crash/post-send DB error never causes duplicate email.
                db.execute(
                    "UPDATE wake_log SET fallback_due_at=NULL, smtp_attempts=smtp_attempts+1, updated_at=? "
                    "WHERE batch_id=?",
                    (now, batch_id),
                )
                return {
                    "batch_id": batch_id,
                    "channel": row["channel"],
                    "wake_epoch": row["wake_epoch"],
                    "title": row["title"],
                    "queued_count": queued_count,
                    "smtp_attempts": row["smtp_attempts"] + 1,
                }
            return None

        return await self.run(op, write=True)

    async def mark_smtp_result(
        self,
        *,
        batch_id: str,
        wake_epoch: int,
        success: bool,
        error: str | None = None,
        retry_delay: float | None = None,
    ) -> None:
        now = time.time()

        def op(db: sqlite3.Connection) -> None:
            if success:
                db.execute(
                    "UPDATE wake_log SET smtp_sent_at=?, smtp_sent_epoch=MAX(smtp_sent_epoch, ?), "
                    "fallback_due_at=CASE WHEN wake_epoch=? THEN NULL ELSE fallback_due_at END, "
                    "last_error=CASE WHEN wake_epoch=? THEN NULL ELSE last_error END, updated_at=? WHERE batch_id=?",
                    (now, wake_epoch, wake_epoch, wake_epoch, now, batch_id),
                )
            elif retry_delay is not None:
                db.execute(
                    "UPDATE wake_log SET fallback_due_at=?, last_error=?, updated_at=? "
                    "WHERE batch_id=? AND wake_epoch=?",
                    (now + retry_delay, error, now, batch_id, wake_epoch),
                )
            else:
                db.execute(
                    "UPDATE wake_log SET fallback_due_at=NULL, last_error=?, updated_at=? "
                    "WHERE batch_id=? AND wake_epoch=?",
                    (error, now, batch_id, wake_epoch),
                )

        await self.run(op, write=True)

    async def list_wake_logs(self, *, limit: int = 30) -> list[dict[str, Any]]:
        cap = max(1, min(limit, 100))

        def op(db: sqlite3.Connection) -> list[dict[str, Any]]:
            rows = db.execute(
                "SELECT * FROM wake_log ORDER BY updated_at DESC LIMIT ?", (cap,)
            ).fetchall()
            return [
                {
                    "batch_id": r["batch_id"],
                    "event_attempted_at": (
                        iso8601(r["event_attempted_at"]) if r["event_attempted_at"] else None
                    ),
                    "event_delivery_count": r["event_delivery_count"],
                    "event_delivered_at": (
                        iso8601(r["event_delivered_at"]) if r["event_delivered_at"] else None
                    ),
                    "fallback_due_at": (
                        iso8601(r["fallback_due_at"]) if r["fallback_due_at"] else None
                    ),
                    "smtp_sent_at": iso8601(r["smtp_sent_at"]) if r["smtp_sent_at"] else None,
                    "smtp_attempts": r["smtp_attempts"],
                    "last_error": r["last_error"],
                }
                for r in rows
            ]

        return await self.run(op, write=False)

    async def claim_due_batch_notification(self) -> dict[str, Any] | None:
        """Atomically claim one finished batch needing a Paseo completion notification."""
        def op(db: sqlite3.Connection) -> dict[str, Any] | None:
            now = time.time()
            self._recover_expired_leases(db, now)
            row = db.execute(
                "SELECT b.batch_id, b.title, b.status, b.notify_paseo_agent_id "
                "FROM batches b "
                "WHERE b.status IN ('completed', 'failed', 'cancelled') "
                "AND b.notify_paseo_agent_id IS NOT NULL "
                "AND b.notify_paseo_agent_id != '' "
                "AND (b.notify_status IS NULL OR b.notify_status = 'pending') "
                "AND b.notified_at IS NULL "
                "AND NOT EXISTS ("
                "  SELECT 1 FROM tasks t "
                "  WHERE t.batch_id = b.batch_id AND t.status IN ('queued', 'claimed', 'running')"
                ") "
                "ORDER BY b.updated_at ASC LIMIT 1"
            ).fetchone()
            if row is None:
                return None

            # Mark 'sending' before releasing transaction so crashes/restarts never double-send.
            db.execute(
                "UPDATE batches SET notify_status='sending', updated_at=? WHERE batch_id=?",
                (now, row["batch_id"]),
            )
            counts: dict[str, int] = {}
            for tr in db.execute(
                "SELECT status, count(*) AS c FROM tasks WHERE batch_id=? GROUP BY status",
                (row["batch_id"],),
            ).fetchall():
                counts[tr["status"]] = tr["c"]
            return {
                "batch_id": row["batch_id"],
                "title": row["title"],
                "status": row["status"],
                "notify_paseo_agent_id": row["notify_paseo_agent_id"],
                "completed_count": counts.get("completed", 0),
                "failed_count": counts.get("failed", 0),
                "cancelled_count": counts.get("cancelled", 0),
            }

        return await self.run(op, write=True)

    async def mark_batch_notify_result(
        self,
        *,
        batch_id: str,
        success: bool,
        error: str | None = None,
    ) -> None:
        now = time.time()

        def op(db: sqlite3.Connection) -> None:
            if success:
                db.execute(
                    "UPDATE batches SET notify_status='sent', notified_at=?, "
                    "notify_error=NULL, updated_at=? WHERE batch_id=?",
                    (now, now, batch_id),
                )
            else:
                db.execute(
                    "UPDATE batches SET notify_status='failed', notified_at=NULL, "
                    "notify_error=?, updated_at=? WHERE batch_id=?",
                    (error, now, batch_id),
                )

        await self.run(op, write=True)
