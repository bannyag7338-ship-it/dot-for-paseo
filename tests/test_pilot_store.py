"""Pilot behaviors: Persistent request/report, claim_request_id replay, lease/deadline/checkpoint/grace."""

from __future__ import annotations

import secrets
import sqlite3
import time
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from fastmcp.client import Client

from dot_bridge.apps import create_admin_app
from dot_bridge.config import FeatureSettings, PilotSettings, Settings
from dot_bridge.engine import DotBridgeEngine
from dot_bridge.errors import BridgeError
from dot_bridge.mcp_server import create_mcp
from dot_bridge.store import BridgeStore


def _store(tmp_path: Path, *, pilot: PilotSettings | None = None, cap: int = 6, **features) -> BridgeStore:
    return BridgeStore(
        tmp_path / "bridge.sqlite3",
        Fernet.generate_key().decode("ascii"),
        max_active_tasks=cap,
        default_lease_seconds=120,
        pilot=pilot,
        features=FeatureSettings(**features),
    )


from dot_bridge.store import iso8601 as iso_of

PILOT = PilotSettings(enabled=True, late_submit_grace_seconds=120, absolute_deadline_seconds=3600)


def _force(store: BridgeStore, task_id: str, **cols) -> None:
    sets = ", ".join(f"{k}=?" for k in cols)
    with sqlite3.connect(store.db_path) as db:
        db.execute(f"UPDATE tasks SET {sets} WHERE task_id=?", (*cols.values(), task_id))
        db.commit()


async def _one(store: BridgeStore, **claim_kw):
    await store.create_batch(title="B", tasks=[{"title": "T", "prompt": "P", "max_attempts": 3}])
    res = await store.claim_tasks(worker_id="w1", limit=1, **claim_kw)
    return res["claimed"][0]


# ---------- ① Persistent request vs Dot self-report ----------


async def test_persistent_default_off_and_unknown_report(tmp_path: Path):
    store = _store(tmp_path)
    await store.initialize()
    b = await store.create_batch(title="B", tasks=[{"title": "T", "prompt": "P"}])
    assert b["persistent_requested"] is False
    assert b["tasks"][0]["persistent"] == {"requested": False, "reported": "unknown", "reported_at": None}


async def test_pilot_default_requests_persistent_but_report_stays_unknown(tmp_path: Path):
    store = _store(tmp_path, pilot=PILOT)
    await store.initialize()
    b = await store.create_batch(title="B", tasks=[{"title": "T", "prompt": "P"}])
    assert b["persistent_requested"] is True
    claimed = (await store.claim_tasks(worker_id="w", limit=1))["claimed"][0]
    # Requested is not reported: Dot never said anything -> unknown.
    assert claimed["persistent"]["requested"] is True
    assert claimed["persistent"]["reported"] == "unknown"
    full = await store.get_batch(b["batch_id"])
    assert full["persistent"]["reported_counts"] == {"persistent": 0, "standard": 0, "unknown": 1}


async def test_explicit_persistent_flag_overrides_default(tmp_path: Path):
    store = _store(tmp_path, pilot=PILOT)
    await store.initialize()
    off = await store.create_batch(title="off", tasks=[{"title": "T", "prompt": "P"}], persistent=False)
    assert off["persistent_requested"] is False
    plain = _store(tmp_path / "x")
    await plain.initialize()
    on = await plain.create_batch(title="on", tasks=[{"title": "T", "prompt": "P"}], persistent=True)
    assert on["tasks"][0]["persistent"]["requested"] is False


async def test_pilot_default_can_be_off_without_disabling_explicit_requests(tmp_path: Path):
    store = _store(tmp_path, pilot=PilotSettings(enabled=True, persistent_default=False))
    await store.initialize()
    task = {"title": "T", "prompt": "P"}
    assert not (await store.create_batch(title="default", tasks=[task]))["persistent_requested"]
    assert (await store.create_batch(title="explicit", tasks=[task], persistent=True))["persistent_requested"]


async def test_dot_self_report_via_claim_progress_heartbeat_submit(tmp_path: Path):
    store = _store(tmp_path, persistent_mode=True)
    await store.initialize()
    await store.create_batch(
        title="B", tasks=[{"title": "A", "prompt": "P"}, {"title": "B", "prompt": "P"}], persistent=True
    )
    first = (await store.claim_tasks(worker_id="w", limit=2, dot_mode="persistent"))["claimed"]
    assert {t["persistent"]["reported"] for t in first} == {"persistent"}
    a, b = first
    await store.report_progress(
        task_id=a["task_id"], claim_token=a["claim_token"], message="m", idempotency_key="k", dot_mode="standard"
    )
    assert (await store.get_task(a["task_id"]))["persistent"]["reported"] == "standard"
    await store.heartbeat(task_id=b["task_id"], claim_token=b["claim_token"], dot_mode="standard")
    assert (await store.get_task(b["task_id"]))["persistent"]["reported"] == "standard"
    out = await store.submit_result(
        task_id=b["task_id"], claim_token=b["claim_token"], status="completed", dot_mode="persistent"
    )
    assert out["persistent"]["reported"] == "persistent"
    with pytest.raises(BridgeError) as exc:
        await store.heartbeat(task_id=a["task_id"], claim_token=a["claim_token"], dot_mode="bogus")
    assert exc.value.code == "invalid_dot_mode"


async def test_claim_reports_parallel_hints_within_cap(tmp_path: Path):
    store = _store(tmp_path, cap=4)
    await store.initialize()
    await store.create_batch(title="B", tasks=[{"title": f"T{i}", "prompt": "P"} for i in range(9)])
    res = await store.claim_tasks(worker_id="w", limit=6)
    assert len(res["claimed"]) == 4  # global cap still wins over limit 6
    assert res["available_slots"] == 0
    assert res["queued_remaining"] == 5
    assert "next_claim_limit" not in res
    again = await store.claim_tasks(worker_id="w", limit=6)
    assert again["claimed"] == [] and again["available_slots"] == 0 and again["queued_remaining"] == 5

    s2 = _store(tmp_path / "two", cap=30)
    await s2.initialize()
    await s2.create_batch(title="B", tasks=[{"title": f"T{i}", "prompt": "P"} for i in range(9)])
    r2 = await s2.claim_tasks(worker_id="w", limit=2)
    assert r2["queued_remaining"] == 7 and r2["next_claim_limit"] == 6  # never above 6


# ---------- ② claim_request_id ----------


async def test_claim_request_id_replays_same_tokens_without_new_attempt(tmp_path: Path):
    store = _store(tmp_path, claim_replay=True)
    await store.initialize()
    await store.create_batch(title="B", tasks=[{"title": f"T{i}", "prompt": "P"} for i in range(3)])
    first = await store.claim_tasks(worker_id="w1", limit=2, claim_request_id="req-1")
    retry = await store.claim_tasks(worker_id="w1", limit=2, claim_request_id="  req-1 ")
    assert retry["replayed"] is True
    assert [(t["task_id"], t["claim_token"], t["attempt"]) for t in retry["claimed"]] == [
        (t["task_id"], t["claim_token"], 1) for t in first["claimed"]
    ]
    assert retry["active_tasks"] == 2  # no extra slot used, third task untouched
    third = await store.claim_tasks(worker_id="w1", limit=6)
    assert len(third["claimed"]) == 1
    # No id -> legacy behavior, a new claim each time.
    assert "replayed" not in third


async def test_claim_request_id_binds_worker_and_request_content(tmp_path: Path):
    store = _store(tmp_path, claim_replay=True)
    await store.initialize()
    await store.create_batch(title="B", tasks=[{"title": f"T{i}", "prompt": "P"} for i in range(3)])
    await store.claim_tasks(worker_id="w1", limit=2, claim_request_id="req-1")
    for kw in ({"worker_id": "w2", "limit": 2}, {"worker_id": "w1", "limit": 1},
               {"worker_id": "w1", "limit": 2, "channel": "other"}):
        with pytest.raises(BridgeError) as exc:
            await store.claim_tasks(claim_request_id="req-1", **kw)
        assert exc.value.code == "claim_request_conflict" and exc.value.status_code == 409
    with pytest.raises(BridgeError) as exc:
        await store.claim_tasks(worker_id="w1", claim_request_id="   ")
    assert exc.value.code == "invalid_claim_request_id"


async def test_claim_request_id_replay_never_returns_dead_tokens(tmp_path: Path):
    store = _store(tmp_path, claim_replay=True)
    await store.initialize()
    await store.create_batch(title="B", tasks=[{"title": "T", "prompt": "P", "max_attempts": 3}])
    first = await store.claim_tasks(worker_id="w1", limit=1, claim_request_id="req-1")
    task = first["claimed"][0]
    _force(store, task["task_id"], lease_until=time.time() - 5)  # expired
    retry = await store.claim_tasks(worker_id="w1", limit=1, claim_request_id="req-1")
    assert retry["replayed"] is True and retry["claimed"] == [] and retry["available_slots"] > 0
    # Re-claim by someone else: the old token is dead and replay must not resurrect it.
    other = (await store.claim_tasks(worker_id="w2", limit=1))["claimed"][0]
    assert other["claim_token"] != task["claim_token"] and other["attempt"] == 2
    retry2 = await store.claim_tasks(worker_id="w1", limit=1, claim_request_id="req-1")
    assert retry2["claimed"] == []
    with pytest.raises(BridgeError) as exc:
        await store.submit_result(task_id=task["task_id"], claim_token=task["claim_token"], status="completed")
    assert exc.value.code == "stale_claim"


async def test_empty_first_claim_replays_even_after_work_arrives(tmp_path: Path):
    store = _store(tmp_path, claim_replay=True)
    await store.initialize()
    empty = await store.claim_tasks(worker_id="w1", limit=1, claim_request_id="req-1")
    assert empty["claimed"] == []
    await store.create_batch(title="B", tasks=[{"title": "T", "prompt": "P"}])
    again = await store.claim_tasks(worker_id="w1", limit=1, claim_request_id="req-1")
    assert again["claimed"] == [] and again["replayed"] is True
    assert again["queued_remaining"] == 1 and again["next_claim_limit"] == 1
    fresh = await store.claim_tasks(worker_id="w1", limit=1, claim_request_id="req-2")
    assert len(fresh["claimed"]) == 1


# ---------- ③ lease renewal, deadline, checkpoint, grace ----------


async def test_progress_renews_lease_only_in_pilot_and_respects_deadline(tmp_path: Path):
    legacy = _store(tmp_path / "a")
    await legacy.initialize()
    t = await _one(legacy)
    _force(legacy, t["task_id"], lease_until=time.time() + 40)
    r = await legacy.report_progress(task_id=t["task_id"], claim_token=t["claim_token"], message="m", idempotency_key="k")
    assert "lease_until" not in r  # legacy progress leaves the lease alone

    pilot = _store(tmp_path / "b", pilot=PILOT)
    await pilot.initialize()
    p = await _one(pilot)
    assert p["deadline_at"] is not None
    soon = time.time() + 40
    _force(pilot, p["task_id"], lease_until=soon)
    r = await pilot.report_progress(task_id=p["task_id"], claim_token=p["claim_token"], message="m", idempotency_key="k")
    assert (await pilot.get_task(p["task_id"]))["status"] == "running"
    assert r["lease_until"] > iso_of(soon)
    # Absolute deadline: lease can never extend past it, even via heartbeat/progress.
    _force(pilot, p["task_id"], deadline_at=time.time() + 50)
    hb = await pilot.heartbeat(task_id=p["task_id"], claim_token=p["claim_token"], lease_seconds=7200)
    dl = (await pilot.get_task(p["task_id"]))["deadline_at"]
    assert hb["lease_until"] == dl
    r2 = await pilot.report_progress(task_id=p["task_id"], claim_token=p["claim_token"], message="m2", idempotency_key="k2")
    assert r2["lease_until"] == dl


async def test_progress_extends_lease_by_claim_lease_length(tmp_path: Path):
    pilot = _store(tmp_path, pilot=PILOT)
    await pilot.initialize()
    p = await _one(pilot, lease_seconds=300)
    _force(pilot, p["task_id"], lease_until=time.time() + 31)
    before = time.time()
    await pilot.report_progress(task_id=p["task_id"], claim_token=p["claim_token"], message="m", idempotency_key="k")
    with sqlite3.connect(pilot.db_path) as db:
        lease = db.execute("SELECT lease_until FROM tasks WHERE task_id=?", (p["task_id"],)).fetchone()[0]
    assert lease >= before + 299


async def test_reclaim_gets_previous_checkpoint_only_in_pilot(tmp_path: Path):
    for pilot, expect in ((PILOT, True), (None, False)):
        store = _store(tmp_path / str(expect), pilot=pilot)
        await store.initialize()
        t = await _one(store)
        await store.report_progress(task_id=t["task_id"], claim_token=t["claim_token"], message="step1", idempotency_key="a")
        await store.report_progress(task_id=t["task_id"], claim_token=t["claim_token"], message="step2 done: X", idempotency_key="b")
        assert "resume_checkpoint" not in t
        _force(store, t["task_id"], lease_until=time.time() - 5)
        again = (await store.claim_tasks(worker_id="w2", limit=1))["claimed"][0]
        assert again["attempt"] == 2
        if expect:
            cp = again["resume_checkpoint"]
            assert cp["message"] == "step2 done: X" and cp["earlier_progress_notes"] == 2
            # Replays of the same claim keep the same checkpoint and do not count own notes.
            await store.report_progress(task_id=t["task_id"], claim_token=again["claim_token"], message="own", idempotency_key="c")
        else:
            assert "resume_checkpoint" not in again


async def test_late_submit_grace_accepts_last_token_once(tmp_path: Path):
    store = _store(tmp_path, pilot=PILOT)
    await store.initialize()
    t = await _one(store)
    _force(store, t["task_id"], lease_until=time.time() - 10)
    out = await store.submit_result(
        task_id=t["task_id"], claim_token=t["claim_token"], status="completed",
        result={"ok": 1}, idempotency_key="idem",
    )
    assert out["status"] == "completed" and out["late_grace"] is True and out["batch_status"] == "completed"
    assert out["attempt"] == 1
    # Retry after lost response is idempotent; a different payload is not.
    again = await store.submit_result(
        task_id=t["task_id"], claim_token=t["claim_token"], status="completed",
        result={"ok": 1}, idempotency_key="idem",
    )
    assert again["deduplicated"] is True
    with pytest.raises(BridgeError) as exc:
        await store.submit_result(task_id=t["task_id"], claim_token=t["claim_token"], status="completed", result={"ok": 2})
    assert exc.value.code == "already_submitted"


async def test_late_submit_grace_refused_when_not_eligible(tmp_path: Path):
    async def expired(name: str, ago: float):
        store = _store(tmp_path / name, pilot=PILOT)
        await store.initialize()
        task = await _one(store)
        _force(store, task["task_id"], lease_until=time.time() - ago)
        return store, task

    # (a) beyond the grace window
    store, a = await expired("a", 500)
    with pytest.raises(BridgeError) as e:
        await store.submit_result(task_id=a["task_id"], claim_token=a["claim_token"], status="completed")
    assert e.value.code == "stale_claim"
    # (b) wrong token inside the window
    store, b = await expired("b", 5)
    with pytest.raises(BridgeError) as e:
        await store.submit_result(task_id=b["task_id"], claim_token="clm_wrong", status="completed")
    assert e.value.code == "stale_claim"
    # (c) re-claimed -> old last token gone, new holder unaffected
    store, c = await expired("c", 5)
    new = (await store.claim_tasks(worker_id="w2", limit=1))["claimed"][0]
    assert new["task_id"] == c["task_id"] and new["attempt"] == 2
    with pytest.raises(BridgeError) as e:
        await store.submit_result(task_id=c["task_id"], claim_token=c["claim_token"], status="completed")
    assert e.value.code == "stale_claim"
    ok = await store.submit_result(task_id=c["task_id"], claim_token=new["claim_token"], status="completed")
    assert ok["status"] == "completed" and "late_grace" not in ok


async def test_late_submit_grace_excludes_cancel_final_failure_and_deadline(tmp_path: Path):
    store = _store(tmp_path, pilot=PILOT)
    await store.initialize()
    # cancelled batch
    bt = await store.create_batch(title="C", tasks=[{"title": "T", "prompt": "P"}])
    c = (await store.claim_tasks(worker_id="w", limit=1))["claimed"][0]
    _force(store, c["task_id"], lease_until=time.time() - 5)
    await store.get_batch(bt["batch_id"])  # recovery -> queued with grace token
    await store.cancel_batch(bt["batch_id"])
    with pytest.raises(BridgeError):
        await store.submit_result(task_id=c["task_id"], claim_token=c["claim_token"], status="completed")
    assert (await store.get_task(c["task_id"]))["status"] == "cancelled"
    # final failure (max_attempts reached)
    await store.create_batch(title="F", tasks=[{"title": "T", "prompt": "P", "max_attempts": 1}])
    f = (await store.claim_tasks(worker_id="w", limit=1))["claimed"][0]
    _force(store, f["task_id"], lease_until=time.time() - 5)
    with pytest.raises(BridgeError):
        await store.submit_result(task_id=f["task_id"], claim_token=f["claim_token"], status="completed")
    assert (await store.get_task(f["task_id"]))["error"] == "lease_expired_max_attempts"
    # absolute deadline expiry (lease capped to deadline): no grace
    await store.create_batch(title="D", tasks=[{"title": "T", "prompt": "P"}])
    d = (await store.claim_tasks(worker_id="w", limit=1))["claimed"][0]
    dead = time.time() - 5
    _force(store, d["task_id"], lease_until=dead, deadline_at=dead)
    with pytest.raises(BridgeError) as e:
        await store.submit_result(task_id=d["task_id"], claim_token=d["claim_token"], status="completed")
    assert e.value.code == "stale_claim"


async def test_grace_disabled_without_pilot_and_progress_not_allowed_in_grace(tmp_path: Path):
    legacy = _store(tmp_path / "legacy")
    await legacy.initialize()
    t = await _one(legacy)
    _force(legacy, t["task_id"], lease_until=time.time() - 5)
    with pytest.raises(BridgeError) as e:
        await legacy.submit_result(task_id=t["task_id"], claim_token=t["claim_token"], status="completed")
    assert e.value.code == "stale_claim"

    store = _store(tmp_path / "pilot", pilot=PILOT)
    await store.initialize()
    p = await _one(store)
    _force(store, p["task_id"], lease_until=time.time() - 5)
    for call in (
        store.heartbeat(task_id=p["task_id"], claim_token=p["claim_token"]),
        store.report_progress(task_id=p["task_id"], claim_token=p["claim_token"], message="m", idempotency_key="k"),
    ):
        with pytest.raises(BridgeError) as e:
            await call
        assert e.value.code == "stale_claim"


async def test_old_database_is_migrated(tmp_path: Path):
    db = tmp_path / "bridge.sqlite3"
    store = _store(tmp_path)
    await store.initialize()
    with sqlite3.connect(db) as c:
        for col in ("persistent_requested", "reported_mode", "reported_at", "lease_seconds",
                    "deadline_at", "last_claim_token", "grace_until"):
            c.execute(f"ALTER TABLE tasks DROP COLUMN {col}")
        c.execute("DROP TABLE claim_replays")
        c.commit()
    store2 = BridgeStore(db, Fernet.generate_key().decode("ascii"), pilot=PILOT)
    await store2.initialize()
    await store2.create_batch(title="B", tasks=[{"title": "T", "prompt": "P"}])
    got = await store2.claim_tasks(worker_id="w", limit=1, claim_request_id="r")
    assert got["claimed"][0]["persistent"]["requested"] is True


# ---------- wiring: Admin API + MCP + CLI ----------


def _settings(tmp_path: Path, **extra) -> Settings:
    return Settings(
        public_base_url="https://dot.example.com",
        owner_key=secrets.token_urlsafe(32),
        api_key=secrets.token_urlsafe(32),
        storage_key=Fernet.generate_key().decode("ascii"),
        config_path=tmp_path / "bridge.pilot.toml",
        db_path=tmp_path / "data-pilot/bridge.sqlite3",
        public_port=18765,
        admin_port=18766,
        notify={"enabled": False},
        skills_dir=tmp_path,
        **extra,
    )


async def test_api_and_mcp_wiring_with_pilot(tmp_path: Path):
    settings = _settings(tmp_path, pilot=PILOT.model_dump())
    engine = DotBridgeEngine(settings)
    await engine.initialize()
    app = create_admin_app(settings, engine=engine)
    h = {"Authorization": f"Bearer {settings.api_key}"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:18766") as adm:
        r = await adm.post("/api/batches", headers=h, json={"title": "B", "tasks": [{"title": "T", "prompt": "P"}]})
        assert r.status_code == 202 and r.json()["persistent_requested"] is True
        r = await adm.post("/api/batches", headers=h, json={"title": "B2", "persistent": False,
                                                           "tasks": [{"title": "T", "prompt": "P"}]})
        assert r.json()["persistent_requested"] is False
        async with Client(create_mcp(engine, auth=None)) as dot:
            args = {"worker_id": "cloud-dot", "limit": 6, "claim_request_id": "c-1", "dot_mode": "persistent"}
            a = (await dot.call_tool("bridge_claim_tasks", args)).data
            b = (await dot.call_tool("bridge_claim_tasks", args)).data
            assert b["replayed"] is True
            assert [t["claim_token"] for t in a["claimed"]] == [t["claim_token"] for t in b["claimed"]]
            assert a["claimed"][0]["persistent"]["reported"] == "persistent"
        got = (await adm.get(f"/api/batches/{r.json()['batch_id']}", headers=h)).json()
        assert got["persistent"]["reported_counts"]["persistent"] == 1


def test_pilot_settings_inert_by_default_and_validated():
    s = PilotSettings()
    assert s.enabled is False
    with pytest.raises(ValueError):
        PilotSettings(unknown_flag=True)
    with pytest.raises(ValueError):
        PilotSettings(late_submit_grace_seconds=100000)
