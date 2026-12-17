"""Optional idle scheduling policy. All SQL runs under the store's writer lock."""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from importlib.util import find_spec

# Only the store generates batch IDs. Ordinary IDs are bat_ + hex, even for
# requests that copy the title, metadata, channel or ID into request_id.
PREFIX = "bat_idle_"
PATTERN = PREFIX + "*"
KST = timezone(timedelta(hours=9))
QUIET = 15 * 60
INTERVAL = 3 * 3600
DAILY_LIMIT = 6
CLAIM_WINDOW = 5 * 60
RUN_LIMIT = 10 * 60
POLL = 60


def content_available() -> bool:
    return find_spec(".idle_content", __package__) is not None


def _day_start(now: float) -> float:
    return (
        datetime.fromtimestamp(now, KST)
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .timestamp()
    )


def initialize(db: sqlite3.Connection, now: float) -> None:
    db.execute("INSERT OR IGNORE INTO bridge_meta(key,value) VALUES ('idle_since',?)", (str(now),))


def _quiet(db: sqlite3.Connection, now: float, *, pending: str | None = None) -> bool:
    # Ignore only the specific pending radar being checked, not the caller's
    # batch/channel filter. A second queued radar also fails this check.
    if db.execute(
        "SELECT 1 FROM tasks WHERE status IN ('queued','claimed','running') AND batch_id IS NOT ? LIMIT 1",
        (pending,),
    ).fetchone():
        return False
    last = db.execute(
        "SELECT MAX(updated_at) FROM tasks WHERE batch_id NOT GLOB ?", (PATTERN,)
    ).fetchone()[0]
    if last is None:
        first = db.execute("SELECT value FROM bridge_meta WHERE key='idle_since'").fetchone()
        if first is None:
            return False
        last = float(first[0])
    return now >= last + QUIET


def _daily_count(db: sqlite3.Connection, now: float) -> int:
    # Count even cancelled/failed reservations. One task, one attempt, never
    # claim yesterday's reservation today: this also bounds actual claims.
    return db.execute(
        "SELECT count(*) FROM batches WHERE batch_id GLOB ? AND created_at>=? AND created_at<?",
        (PATTERN, _day_start(now), _day_start(now) + 86400),
    ).fetchone()[0]


def _subscriptions(db: sqlite3.Connection, now: float, owner: str, event: str) -> list[str]:
    """Select wake targets only; this never authenticates a caller or grants scopes."""
    rows = db.execute(
        "SELECT subscription_id, grant_id FROM subscriptions "
        "WHERE owner=? AND event_name=? AND channel='default' "
        "AND (expires_at IS NULL OR expires_at>?) ORDER BY subscription_id",
        (owner, event, now),
    ).fetchall()
    has_grants = db.execute(
        "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='oauth_grants'"
    ).fetchone()
    targets = []
    for sub in rows:
        if sub["grant_id"] is not None:
            if not has_grants:
                continue
            grant = db.execute(
                "SELECT scopes FROM oauth_grants WHERE grant_id=? AND subject=? AND refresh_expires_at>?",
                (sub["grant_id"], owner, now),
            ).fetchone()
            if not grant:
                continue
            try:
                scopes = json.loads(grant["scopes"])
            except (TypeError, ValueError):
                continue
            if not isinstance(scopes, list) or not all(
                scope in scopes for scope in ("events:read", "tasks:work")
            ):
                continue
        # Pre-grant subscriptions retain notification compatibility only.
        targets.append(sub["subscription_id"])
    return targets


def reserve(
    db: sqlite3.Connection, now: float, owner: str, event: str, *, persistent_requested: bool
) -> tuple[str, str, str] | None:
    if not _quiet(db, now):
        return None
    seq, last = db.execute(
        "SELECT count(*), MAX(created_at) FROM batches WHERE batch_id GLOB ?", (PATTERN,)
    ).fetchone()
    if (last is not None and now < last + INTERVAL) or _daily_count(db, now) >= DAILY_LIMIT:
        return None
    subs = _subscriptions(db, now, owner, event)
    if not subs:
        return None
    from .idle_content import TOPICS, prompt

    topic = TOPICS[seq % len(TOPICS)]
    title = f"[유휴 조사] {topic}"
    batch_id = PREFIX + secrets.token_hex(8)
    db.execute(
        "INSERT INTO batches(batch_id,title,status,created_at,updated_at) VALUES (?,?,'queued',?,?)",
        (batch_id, title, now, now),
    )
    db.execute(
        "INSERT INTO tasks(task_id,batch_id,seq,title,prompt,status,max_attempts,created_at,updated_at,"
        "persistent_requested) VALUES (?,?,1,?,?,'queued',1,?,?,?)",
        (
            f"tsk_{secrets.token_hex(8)}",
            batch_id,
            title,
            prompt(topic, datetime.fromtimestamp(now, KST).date()),
            now,
            now,
            int(persistent_requested),
        ),
    )
    cycle, position = divmod(seq, len(TOPICS))
    return batch_id, title, subs[(cycle + position) % len(subs)]


def cancel_pending(db: sqlite3.Connection, batch_id: str, now: float) -> None:
    if not db.execute(
        "UPDATE tasks SET status='cancelled', updated_at=? WHERE batch_id=? AND status='queued'",
        (now, batch_id),
    ).rowcount:
        return  # An already claimed task keeps its lease.
    db.execute(
        "UPDATE batches SET status='cancelled', updated_at=? WHERE batch_id=?", (now, batch_id)
    )
    db.execute(
        "UPDATE deliveries SET status='cancelled', leased_until=NULL, updated_at=? "
        "WHERE batch_id=? AND status='pending'",
        (now, batch_id),
    )
    db.execute(
        "UPDATE wake_log SET fallback_due_at=NULL, slot_blocked=0, updated_at=? WHERE batch_id=?",
        (now, batch_id),
    )


def reconcile(
    db: sqlite3.Connection, now: float, enabled: bool, owner: str, event: str
) -> str | None:
    """Keep only a claimable reservation; never reschedule an uncertain wake."""
    queued = db.execute(
        "SELECT batch_id, created_at, attempt FROM tasks WHERE status='queued' AND batch_id GLOB ?",
        (PATTERN,),
    ).fetchall()
    for row in queued:
        bid = row["batch_id"]
        if (
            enabled
            and len(queued) == 1
            and row["attempt"] == 0
            and _day_start(now) <= row["created_at"] <= now
            and now < row["created_at"] + CLAIM_WINDOW
            and _quiet(db, now, pending=bid)
            and _daily_count(db, now) <= DAILY_LIMIT
            and (
                wake := db.execute(
                    "SELECT d.subscription_id FROM deliveries d JOIN wake_log w USING(batch_id,wake_epoch) "
                    "JOIN batches b USING(batch_id) WHERE d.batch_id=? AND w.slot_blocked=0 "
                    "AND b.channel='default' AND b.status='queued' AND d.event_name=? "
                    "AND (d.status='delivered' OR (d.status='pending' AND d.attempts=0 "
                    "AND (d.leased_until IS NULL OR d.leased_until>?)))",
                    (bid, event, now),
                ).fetchone()
            )
            and wake[0] in _subscriptions(db, now, owner, event)
        ):
            return bid
        cancel_pending(db, bid, now)
    return None
