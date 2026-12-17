"""Tests for atomic SQLite task queue, 6-task active cap, claim_token, lease expiry, and idempotency."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from dot_bridge.errors import BridgeError
from dot_bridge.store import BridgeStore


def _make_store(tmp_path: Path, *, snapshot: Path | None = None) -> BridgeStore:
    return BridgeStore(
        tmp_path / "bridge.sqlite3",
        Fernet.generate_key().decode("ascii"),
        max_active_tasks=6,
        default_lease_seconds=120,
        state_snapshot_path=snapshot,
    )


async def test_concurrent_claims_and_global_six_active_cap(tmp_path: Path):
    snap = tmp_path / "state.json"
    store = _make_store(tmp_path, snapshot=snap)
    await store.initialize()

    tasks = [{"title": f"Task {i}", "prompt": f"Research item {i}"} for i in range(10)]
    batch = await store.create_batch(title="10-task batch", tasks=tasks)
    assert batch["task_count"] == 10

    # Concurrent claims from 4 callers asking for 6 each must NEVER exceed 6 total or duplicate tasks!
    results = await asyncio.gather(
        store.claim_tasks(worker_id="w1", limit=6),
        store.claim_tasks(worker_id="w2", limit=6),
        store.claim_tasks(worker_id="w3", limit=6),
        store.claim_tasks(worker_id="w4", limit=6),
    )
    claimed_ids = [t["task_id"] for r in results for t in r["claimed"]]
    assert len(claimed_ids) == 6
    assert len(set(claimed_ids)) == 6

    # Further claim while 6 are active must return 0
    extra = await store.claim_tasks(worker_id="w5", limit=6)
    assert extra["claimed"] == []
    assert extra["active_tasks"] == 6

    # state.json snapshot exists and never leaks claim_token
    snap_data = json.loads(snap.read_text(encoding="utf-8"))
    assert len(snap_data["tasks"]) == 10
    assert all("claim_token" not in t for t in snap_data["tasks"])


async def test_lease_expiry_reclaims_and_rejects_late_stale_token(tmp_path: Path):
    store = _make_store(tmp_path)
    await store.initialize()

    await store.create_batch(
        title="Lease test",
        tasks=[{"title": "T1", "prompt": "P1", "max_attempts": 2}],
    )
    first = await store.claim_tasks(worker_id="worker-old", limit=1, lease_seconds=60)
    assert len(first["claimed"]) == 1
    task_id = first["claimed"][0]["task_id"]
    old_token = first["claimed"][0]["claim_token"]

    # Force lease expiration in DB
    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE tasks SET lease_until = ? WHERE task_id = ?", (time.time() - 5, task_id))
        db.commit()

    # Old worker's heartbeat and late submit must both be rejected with 409 stale_claim
    with pytest.raises(BridgeError) as exc_hb:
        await store.heartbeat(task_id=task_id, claim_token=old_token)
    assert exc_hb.value.code == "stale_claim"
    assert exc_hb.value.status_code == 409

    with pytest.raises(BridgeError) as exc_sub:
        await store.submit_result(
            task_id=task_id,
            claim_token=old_token,
            status="completed",
            result={"ok": True},
        )
    assert exc_sub.value.code == "stale_claim"

    # New worker claims the recovered task and gets a fresh token
    second = await store.claim_tasks(worker_id="worker-new", limit=1, lease_seconds=60)
    assert len(second["claimed"]) == 1
    new_token = second["claimed"][0]["claim_token"]
    assert new_token != old_token
    assert second["claimed"][0]["attempt"] == 2

    # Submitting with old token still fails; submitting with new token succeeds
    with pytest.raises(BridgeError) as exc_old:
        await store.submit_result(
            task_id=task_id, claim_token=old_token, status="completed", result={"bad": 1}
        )
    assert exc_old.value.code == "stale_claim"

    done = await store.submit_result(
        task_id=task_id,
        claim_token=new_token,
        status="completed",
        result={"verified": 42},
        sources=["https://example.com/official"],
        unverified=[],
        idempotency_key="sub-1",
    )
    assert done["status"] == "completed"
    assert done["deduplicated"] is False

    # Identical retry is idempotent
    retry = await store.submit_result(
        task_id=task_id,
        claim_token=new_token,
        status="completed",
        result={"verified": 42},
        sources=["https://example.com/official"],
        unverified=[],
        idempotency_key="sub-1",
    )
    assert retry["deduplicated"] is True
    assert retry["result"] == {"verified": 42}

    # Conflicting overwrite with different payload is rejected
    with pytest.raises(BridgeError) as exc_ov:
        await store.submit_result(
            task_id=task_id,
            claim_token=new_token,
            status="completed",
            result={"verified": 999},
            idempotency_key="sub-2",
        )
    assert exc_ov.value.code == "already_submitted"


async def test_max_attempts_marks_task_failed_after_expiry(tmp_path: Path):
    store = _make_store(tmp_path)
    await store.initialize()

    batch = await store.create_batch(
        title="Max attempt test",
        tasks=[{"title": "T1", "prompt": "P1", "max_attempts": 1}],
    )
    claim = await store.claim_tasks(worker_id="w1", limit=1)
    task_id = claim["claimed"][0]["task_id"]

    with sqlite3.connect(store.db_path) as db:
        db.execute("UPDATE tasks SET lease_until = ? WHERE task_id = ?", (time.time() - 1, task_id))
        db.commit()

    status = await store.get_batch(batch["batch_id"])
    assert status["status"] == "failed"
    assert status["tasks"][0]["status"] == "failed"
    assert status["tasks"][0]["error"] == "lease_expired_max_attempts"


async def test_progress_idempotency_and_snapshot_failure_non_fatal(tmp_path: Path):
    # Point state_snapshot_path to a directory so os.replace fails on Windows — DB writes must still succeed!
    bad_snap = tmp_path / "dir_collision"
    bad_snap.mkdir()
    store = _make_store(tmp_path, snapshot=bad_snap)
    await store.initialize()

    await store.create_batch(title="Snap resilience", tasks=[{"title": "T1", "prompt": "P1"}])
    claimed = await store.claim_tasks(worker_id="w1", limit=1)
    t = claimed["claimed"][0]

    p1 = await store.report_progress(
        task_id=t["task_id"], claim_token=t["claim_token"], message="step 1", idempotency_key="k1"
    )
    assert p1["deduplicated"] is False

    p1_dup = await store.report_progress(
        task_id=t["task_id"], claim_token=t["claim_token"], message="step 1", idempotency_key="k1"
    )
    assert p1_dup["deduplicated"] is True

    with pytest.raises(BridgeError) as exc_conflict:
        await store.report_progress(
            task_id=t["task_id"],
            claim_token=t["claim_token"],
            message="different",
            idempotency_key="k1",
        )
    assert exc_conflict.value.code == "idempotency_conflict"
