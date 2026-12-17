"""Production opt-ins, grant isolation and transaction-time lease checks (no network)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
from contextlib import closing
from types import SimpleNamespace

import httpx
import pytest
from cryptography.fernet import Fernet
from fastmcp.client import Client
from fastmcp.exceptions import ToolError

from dot_bridge import mcp_server
from dot_bridge import store as store_module
from dot_bridge.apps import create_public_app
from dot_bridge.config import FeatureSettings, PilotSettings, Settings
from dot_bridge.engine import DotBridgeEngine
from dot_bridge.errors import BridgeError
from dot_bridge.store import BridgeStore, iso8601

TASK = {"title": "Synthetic", "prompt": "Local regression only"}


def _settings(tmp_path, **feature_flags):
    return Settings(
        public_base_url="https://bridge.example.invalid",
        redirect_uri="https://client.example.invalid/callback",
        owner_key="a" * 32,
        api_key="b" * 32,
        storage_key=Fernet.generate_key().decode(),
        db_path=tmp_path / "test.sqlite3",
        max_active_tasks=18,
        features=FeatureSettings(**feature_flags),
        readonly_roots={"test": tmp_path},
    )


async def test_three_oauth_grants_replay_same_worker_and_request_id(tmp_path, monkeypatch):
    settings = _settings(tmp_path, claim_replay=True, persistent_mode=True)
    engine = DotBridgeEngine(settings)
    app = create_public_app(settings, engine=engine, start_worker=False)
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=settings.public_base_url,
    ) as http:
        provider = app.state.auth
        scopes = ["events:read", "tasks:work"]
        grants = [await provider._db(lambda db: provider._issue(db, scopes)) for _ in range(3)]
        batch = await engine.enqueue_batch(title="Multi-account", tasks=[TASK] * 20)
        args = {"worker_id": "cloud-dot", "claim_request_id": "shared", "batch_id": batch["batch_id"]}

        async def call(token, **overrides):
            response = await http.post(
                "/mcp",
                headers={"Accept": "application/json, text/event-stream",
                         "Authorization": f"Bearer {token.access_token}"},
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                    "name": "bridge_claim_tasks", "arguments": {**args, **overrides},
                }},
            )
            assert response.status_code == 200
            assert "result" in response.json(), response.json()
            return response.json()["result"]

        # Even a valid bearer with no trusted grant identity must not claim or read a replay.
        with monkeypatch.context() as patch:
            patch.setattr(mcp_server, "get_access_token", lambda: None)
            denied = await call(grants[0])
            assert denied["isError"] and "unidentified_grant" in denied["content"][0]["text"]

        started = [(await call(g, dot_mode="persistent"))["structuredContent"] for g in grants]
        tokens = {task["claim_token"] for group in started for task in group["claimed"]}
        assert len(tokens) == 18 and [len(group["claimed"]) for group in started] == [6, 6, 6]
        assert started[-1]["available_slots"] == 0 and started[-1]["queued_remaining"] == 2
        blocked = (await call(grants[0], claim_request_id="empty"))["structuredContent"]
        assert blocked["claimed"] == [] and blocked["available_slots"] == 0 and "note" not in blocked

        oauth_client = await provider.get_client(settings.client_id)
        refresh = await provider.load_refresh_token(oauth_client, grants[0].refresh_token)
        rotated = await provider.exchange_refresh_token(oauth_client, refresh, scopes)
        task = started[0]["claimed"][0]
        await engine.store.heartbeat(task_id=task["task_id"], claim_token=task["claim_token"], dot_mode="standard")
        replay = (await call(rotated, dot_mode="persistent"))["structuredContent"]
        assert replay["replayed"] and replay["claimed"][0]["persistent"]["reported"] == "standard"
        assert [t["claim_token"] for t in replay["claimed"]] == [t["claim_token"] for t in started[0]["claimed"]]
        assert replay["queued_remaining"] == 2 and replay["available_slots"] == 0
        await engine.store.submit_result(task_id=task["task_id"], claim_token=task["claim_token"], status="completed")
        empty = (await call(rotated, claim_request_id="empty"))["structuredContent"]
        assert empty["replayed"] and empty["claimed"] == []
        assert empty["available_slots"] == empty["next_claim_limit"] == 1


async def test_production_mode_legacy_shape_and_retry_does_not_overwrite(tmp_path):
    engine = DotBridgeEngine(_settings(tmp_path, persistent_mode=True))
    await engine.initialize()
    batch = await engine.enqueue_batch(title="Modes", tasks=[TASK] * 3)
    tasks = (await engine.store.claim_tasks(worker_id="cloud-dot"))["claimed"]
    assert all(t["persistent"]["requested"] and t["deadline_at"] is None for t in tasks)
    for index, (task, result, reported) in enumerate(zip(
        tasks, [{"mode": " Persistent "}, {"mode": "unknown"}, {"mode": "unconfirmed"}],
        ["persistent", "unknown", "unknown"], strict=True,
    )):
        args = {"task_id": task["task_id"], "claim_token": task["claim_token"]}
        if index == 0:
            progress = dict(args, message="At checkpoint", idempotency_key="p")
            await engine.store.report_progress(**progress, dot_mode="persistent")
            await engine.store.heartbeat(**args, dot_mode="standard")
            assert (await engine.store.report_progress(**progress, dot_mode="persistent"))["deduplicated"]
            assert (await engine.store.get_task(task["task_id"]))["persistent"]["reported"] == "standard"
        submit = dict(args, status="completed", result=result)
        saved = await engine.store.submit_result(**submit)
        retry = await engine.store.submit_result(**submit, dot_mode="standard")
        assert saved["persistent"]["reported"] == reported and retry["persistent"] == saved["persistent"]
        assert (saved["persistent"]["reported_at"] is None) == (index == 2)
    assert (await engine.store.get_batch(batch["batch_id"]))["persistent"]["reported_counts"] == {
        "persistent": 1, "standard": 0, "unknown": 2,
    }


async def test_features_off_accepts_new_arguments_and_old_read_tool(tmp_path):
    settings = _settings(tmp_path)
    (tmp_path / "sample.txt").write_text("public reference", encoding="utf-8")
    engine = DotBridgeEngine(settings)
    await engine.initialize()
    batch = await engine.enqueue_batch(title="Off", tasks=[TASK] * 2, persistent=True)
    assert not batch["persistent_requested"]
    async with Client(mcp_server.create_mcp(engine, auth=None)) as client:
        args = {"limit": 1, "claim_request_id": "same", "dot_mode": "persistent"}
        first, second = [(await client.call_tool("bridge_claim_tasks", args)).data for _ in range(2)]
        one, two = first["claimed"][0], second["claimed"][0]
        assert one["task_id"] != two["task_id"] and "replayed" not in second
        assert one["persistent"]["reported"] == "unknown"
        read_args = {"root_alias": "test", "rel_path": "sample.txt"}
        with pytest.raises(ToolError, match="feature_disabled"):
            await client.call_tool("repo_read_chunk", read_args)
        assert (await client.call_tool("repo_read_file", read_args)).data["content"] == "public reference"


async def test_recovery_checkpoint_and_progress_snapshot_without_production_deadline(tmp_path, monkeypatch):
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.value))
    snapshot = tmp_path / "state.json"
    store = BridgeStore(tmp_path / "test.sqlite3", Fernet.generate_key().decode(),
                        features=FeatureSettings(progress_renews_lease=True, checkpoint_resume=True),
                        state_snapshot_path=snapshot)
    await store.initialize()
    batch = await store.create_batch(title="Checkpoint", tasks=[TASK])
    task = (await store.claim_tasks(worker_id="cloud-dot", lease_seconds=120))["claimed"][0]
    args = {"task_id": task["task_id"], "claim_token": task["claim_token"]}
    for step in range(1, 151):  # >4 hours elapsed, 100 seconds between notes
        clock.value = 1000.0 + step * 100
        note = await store.report_progress(**args, message=f"step {step}", idempotency_key=str(step))
        assert note["lease_until"] == iso8601(clock.value + 120)
    assert task["deadline_at"] is None
    current = (await store.get_batch(batch["batch_id"]))["tasks"][0]["latest_progress"]
    assert current["message"] == "step 150"
    assert json.loads(snapshot.read_text(encoding="utf-8"))["tasks"][0]["latest_progress"] == current
    clock.value += 121
    new_task = (await store.claim_tasks(worker_id="cloud-dot"))["claimed"][0]
    assert new_task["claim_token"] != task["claim_token"]
    assert new_task["resume_checkpoint"]["message"] == "step 150"


@pytest.mark.parametrize("operation", ["heartbeat", "report_progress", "submit_result"])
async def test_lease_clock_is_sampled_after_waiting_for_sqlite_writer(tmp_path, monkeypatch, operation):
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.value))
    store = BridgeStore(tmp_path / "test.sqlite3", Fernet.generate_key().decode())
    await store.initialize()
    await store.create_batch(title="lock", tasks=[TASK])
    task = (await store.claim_tasks(worker_id="cloud-dot", lease_seconds=30))["claimed"][0]
    blocked = threading.Event()
    connect = store._connect

    def traced_connect():
        db = connect()
        db.set_trace_callback(lambda sql: blocked.set() if sql == "BEGIN IMMEDIATE" else None)
        return db

    monkeypatch.setattr(store, "_connect", traced_connect)
    request = {"task_id": task["task_id"], "claim_token": task["claim_token"]}
    if operation == "report_progress":
        request.update(message="late", idempotency_key="p")
    elif operation == "submit_result":
        request.update(status="completed")
    with closing(sqlite3.connect(store.db_path)) as hold:
        hold.execute("BEGIN IMMEDIATE")
        pending = asyncio.create_task(getattr(store, operation)(**request))
        assert await asyncio.to_thread(blocked.wait, 3)
        clock.value = 1031.0
        hold.commit()
    with pytest.raises(BridgeError, match="Claim token") as err:
        await pending
    assert err.value.code == "stale_claim"


async def test_snapshot_replace_does_not_hold_write_lock(tmp_path, monkeypatch):
    store = BridgeStore(tmp_path / "test.sqlite3", Fernet.generate_key().decode(),
                        state_snapshot_path=tmp_path / "state.json")
    await store.initialize()
    writing, release = threading.Event(), threading.Event()
    replace = store_module.os.replace

    def slow_replace(src, dst):
        writing.set()
        assert release.wait(5)
        return replace(src, dst)

    monkeypatch.setattr(store_module.os, "replace", slow_replace)
    pending = asyncio.create_task(store.create_batch(title="snapshot", tasks=[TASK]))
    try:
        assert await asyncio.to_thread(writing.wait, 3)
        await asyncio.wait_for(store.run(lambda db: db.execute("SELECT 1").fetchone()[0]), timeout=2)
    finally:
        release.set()
        await pending


@pytest.mark.parametrize("after_deadline", [False, True])
async def test_pilot_grace_never_crosses_absolute_deadline(tmp_path, monkeypatch, after_deadline):
    clock = SimpleNamespace(value=1000.0)
    monkeypatch.setattr(store_module, "time", SimpleNamespace(time=lambda: clock.value))
    store = BridgeStore(tmp_path / "test.sqlite3", Fernet.generate_key().decode(),
                        pilot=PilotSettings(enabled=True, absolute_deadline_seconds=60))
    await store.initialize()
    await store.create_batch(title="Deadline", tasks=[TASK])
    task = (await store.claim_tasks(worker_id="cloud-dot", lease_seconds=30))["claimed"][0]
    clock.value = 1031.0
    assert (await store.get_task(task["task_id"]))["status"] == "queued"
    clock.value = 1060.0 if after_deadline else 1059.0
    args = {"task_id": task["task_id"], "claim_token": task["claim_token"], "status": "completed"}
    if after_deadline:
        with pytest.raises(BridgeError) as err:
            await store.submit_result(**args)
        assert err.value.code == "stale_claim"
    else:
        assert (await store.submit_result(**args))["late_grace"]
