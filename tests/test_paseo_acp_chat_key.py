"""Chat-key endpoints: ACP adapter to loopback admin app, all in memory (no listener, no network)."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from dot_bridge import paseo_acp_text as text
from dot_bridge.apps import create_admin_app, create_public_app
from dot_bridge.config import Settings, read_acp_minimal
from dot_bridge.engine import DotBridgeEngine
from dot_bridge.paseo_acp_queue import Session, client, message

CHAT = secrets.token_urlsafe(32)
TURN = "0123456789abcdef0123456789abcdef"
OTHER = "fedcba9876543210fedcba9876543210"


def make_settings(tmp_path: Path, chat_key=CHAT) -> Settings:
    (tmp_path / "skills").mkdir(parents=True, exist_ok=True)
    return Settings(
        public_base_url="https://dot.example.com",
        redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect",
        owner_key=secrets.token_urlsafe(32),
        api_key=secrets.token_urlsafe(32),
        storage_key=Fernet.generate_key().decode("ascii"),
        chat_key=chat_key,
        db_path=tmp_path / "bridge.sqlite3",
        skills_dir=tmp_path / "skills",
    )


async def make_app(tmp_path: Path, **kwargs):
    settings = make_settings(tmp_path, **kwargs)
    engine = DotBridgeEngine(settings)
    await engine.initialize()
    return settings, engine, create_admin_app(settings, engine=engine)


def payload(question="안녕", lang=text.KO, key=TURN):
    prompt = message(question, None, lang=lang)
    return {
        "request_id": key,
        "title": text.NAME[lang],
        "channel": "default",
        "persistent": True,
        "instructions": text.RULES[lang],
        "tasks": [{"title": text.TASK_TITLE[lang], "prompt": prompt, "max_attempts": 1}],
    }


def auth(key=CHAT, turn=None):
    headers = {"Authorization": f"Bearer {key}"}
    if turn:
        headers["X-Dot-Turn"] = turn
    return headers


def http_for(app):
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:8766"
    )


async def worker(engine, answer="확인"):
    """Complete the one queued task the way a worker would."""
    for _ in range(200):
        got = (await engine.store.claim_tasks(worker_id="w", limit=1))["claimed"]
        if got:
            await engine.store.submit_result(
                task_id=got[0]["task_id"],
                claim_token=got[0]["claim_token"],
                status="completed",
                result={"answer": answer},
                sources=[],
                unverified=[],
            )
            return
        await asyncio.sleep(0.02)
    raise AssertionError("no task")


@pytest.mark.parametrize(("lang", "question"), [(text.KO, "안녕"), (text.EN, "hello")])
async def test_session_end_to_end_and_no_raw_turn_key(tmp_path, lang, question):
    settings, engine, app = await make_app(tmp_path)
    out = []
    session = Session(lang=lang)
    async with client(8766, CHAT, httpx.ASGITransport(app=app), chat=True) as http:
        job = asyncio.create_task(worker(engine, "answer-ok"))
        await session.run(http, question, out.append, interval=0.05)
        await job
        (turn,) = session.turns.values()
        assert "answer-ok" in out[-1]
        # Read and cancel go through the same pairing check.
        await session.run(http, f"{text.COMMANDS[0 if lang == text.KO else 1][1]} {turn.batch}",
                          out.append)
        assert "answer-ok" in out[-1]
    raw = Path(settings.db_path).read_bytes()
    assert turn.key.encode() not in raw
    rows = sqlite3.connect(settings.db_path).execute("SELECT request_id FROM batch_requests")
    (request_id,) = rows.fetchone()
    assert request_id.startswith("dotchat1:") and turn.key not in request_id


async def test_retry_returns_original_key_and_same_batch(tmp_path):
    settings, engine, app = await make_app(tmp_path)
    async with http_for(app) as http:
        first = await http.post("/api/chat/batches", json=payload(), headers=auth())
        again = await http.post("/api/chat/batches", json=payload(), headers=auth())
        assert first.status_code == again.status_code == 202
        assert first.json()["request_id"] == again.json()["request_id"] == TURN
        assert first.json()["batch_id"] == again.json()["batch_id"]
        changed = await http.post(
            "/api/chat/batches", json=payload("다른 질문"), headers=auth()
        )
        assert changed.status_code == 409


async def test_other_turn_cannot_read_or_cancel(tmp_path):
    _, engine, app = await make_app(tmp_path)
    async with http_for(app) as http:
        batch = (await http.post("/api/chat/batches", json=payload(), headers=auth())).json()
        path = f"/api/chat/batches/{batch['batch_id']}"
        assert (await http.get(path, headers=auth(turn=OTHER))).status_code == 404
        assert (await http.get(path, headers=auth())).status_code == 400
        assert (await http.get(path, headers=auth(turn=TURN.upper()))).status_code == 400
        assert (await http.post(path + "/cancel", json={}, headers=auth(turn=OTHER))).status_code == 404
        assert (await engine.store.get_batch(batch["batch_id"]))["status"] == "queued"
        # A second batch of another turn is not reachable with this turn's key either.
        second = (
            await http.post("/api/chat/batches", json=payload("두번째", key=OTHER), headers=auth())
        ).json()
        assert (
            await http.get(f"/api/chat/batches/{second['batch_id']}", headers=auth(turn=TURN))
        ).status_code == 404
        assert (await http.get(path, headers=auth(turn=TURN))).json()["batch_id"] == batch["batch_id"]
        done = await http.post(path + "/cancel", json={}, headers=auth(turn=TURN))
        assert done.json()["cancelled"] is True
        assert (await http.get(path.replace("bat_", "xxx_"), headers=auth(turn=TURN))).status_code == 404


async def test_apps_and_keys_stay_separated(tmp_path):
    settings, engine, app = await make_app(tmp_path)
    async with http_for(app) as http:
        for method, path in (
            ("GET", "/api/batches"),
            ("GET", "/api/subscriptions"),
            ("GET", "/api/wake-log"),
            ("GET", "/api/tasks/tsk_0123456789abcdef"),
            ("POST", "/api/batches"),
        ):
            r = await http.request(method, path, headers=auth(), json={} if method == "POST" else None)
            assert r.status_code == 401, path
        # The admin key never opens the chat routes; admin routes still take it.
        r = await http.post("/api/chat/batches", json=payload(), headers=auth(settings.api_key))
        assert r.status_code == 401
        assert (await http.get("/api/chat/batches/bat_0123456789abcdef",
                               headers=auth(settings.api_key, TURN))).status_code == 401
        assert (await http.get("/api/batches", headers=auth(settings.api_key))).status_code == 200
        assert (await http.get("/api/chat/batches")).status_code in (401, 405)
        assert (await http.post("/api/chat/batches", json=payload())).status_code == 401
        # No listing/subscription routes under the chat prefix.
        assert (await http.get("/api/chat/subscriptions", headers=auth())).status_code == 404
    (tmp_path / "pub").mkdir()
    public_settings = make_settings(tmp_path / "pub")
    public = create_public_app(public_settings, start_worker=False)
    assert all(not getattr(route, "path", "").startswith("/api") for route in public.routes)


async def test_unset_chat_key_registers_no_route(tmp_path):
    settings, engine, app = await make_app(tmp_path, chat_key=None)
    assert all("/chat" not in getattr(route, "path", "") for route in app.routes)
    async with http_for(app) as http:
        r = await http.post("/api/chat/batches", json=payload(), headers=auth(settings.api_key))
        assert r.status_code == 404
        assert (await http.get("/api/batches", headers=auth(settings.api_key))).status_code == 200


def corrupt(**changes):
    def build():
        body = payload()
        for key, value in changes.items():
            if key.startswith("task_"):
                body["tasks"][0][key[5:]] = value
            else:
                body[key] = value
        return body

    return build


BAD = {
    "extra_field": lambda: {**payload(), "metadata": {}},
    "missing_field": lambda: {k: v for k, v in payload().items() if k != "persistent"},
    "extra_task_field": lambda: {**payload(), "tasks": [{**payload()["tasks"][0], "x": 1}]},
    "two_tasks": lambda: {**payload(), "tasks": payload()["tasks"] * 2},
    "channel": corrupt(channel="other"),
    "persistent_false": corrupt(persistent=False),
    "persistent_one": corrupt(persistent=1),
    "title": corrupt(title="x"),
    "mixed_language": corrupt(instructions=text.RULES[text.EN]),
    "task_title": corrupt(task_title="x"),
    "attempts_two": corrupt(task_max_attempts=2),
    "attempts_bool": corrupt(task_max_attempts=True),
    "request_id_short": corrupt(request_id="abc"),
    "request_id_upper": corrupt(request_id=TURN.upper()),
    "request_id_int": corrupt(request_id=5),
    "empty_question": corrupt(
        task_prompt=f"{text.RULES[text.KO]}\n{text.TEXT[text.KO]['question_header']}\n  \n"
    ),
    "no_header": corrupt(task_prompt="아무 질문"),
    "secret": corrupt(
        task_prompt=f"{text.RULES[text.KO]}\n{text.TEXT[text.KO]['question_header']}\napi_key=1234"
    ),
    "path": corrupt(
        task_prompt=f"{text.RULES[text.KO]}\n{text.TEXT[text.KO]['question_header']}\nC:\\private"
    ),
    "list_body": lambda: [],
}


@pytest.mark.parametrize("name", sorted(BAD))
async def test_bad_bodies_enqueue_nothing(tmp_path, name):
    _, engine, app = await make_app(tmp_path)
    async with http_for(app) as http:
        r = await http.post("/api/chat/batches", json=BAD[name](), headers=auth())
        assert r.status_code == 422
        assert (await http.get("/api/batches", headers=auth(engine.settings.api_key))).json() == {
            "batches": []
        }


async def test_malformed_transport(tmp_path):
    _, engine, app = await make_app(tmp_path)
    good = json.dumps(payload())
    duplicate = good.replace('"channel": "default"', '"channel": "default", "channel": "default"')
    assert duplicate != good
    async with http_for(app) as http:
        send = lambda **kw: http.post("/api/chat/batches", **kw)  # noqa: E731
        assert (await send(content=duplicate, headers={**auth(), "Content-Type": "application/json"})
                ).status_code == 400
        assert (await send(content="{", headers={**auth(), "Content-Type": "application/json"})
                ).status_code == 400
        assert (await send(content="NaN", headers={**auth(), "Content-Type": "application/json"})
                ).status_code == 400
        assert (await send(content=good, headers={**auth(), "Content-Type": "text/plain"})
                ).status_code == 415
        ok = await send(content=good, headers={**auth(), "Content-Type": "application/json"})
        assert ok.status_code == 202
        assert (await http.get("/api/batches", headers=auth(engine.settings.api_key))).json()[
            "batches"
        ][0]["batch_id"] == ok.json()["batch_id"]


def test_chat_key_rules(tmp_path):
    for bad in ("", "short", "a" * 129, "한" * 40, "a b" * 20, "a" * 31):
        with pytest.raises(ValueError):
            make_settings(tmp_path, chat_key=bad)
    settings = make_settings(tmp_path)
    for field in ("api_key", "owner_key", "storage_key"):
        with pytest.raises(ValueError):
            Settings(**{**settings.model_dump(), "chat_key": getattr(settings, field)})


def write(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_acp_minimal_config(tmp_path):
    ok = write(tmp_path / "a.toml", f'host = "127.0.0.1"\nadmin_port = 18766\nchat_key = "{CHAT}"\n')
    assert read_acp_minimal(ok) == ("127.0.0.1", 18766, CHAT)
    assert read_acp_minimal(tmp_path / "missing.toml") is None
    # Not the three-key shape: left to the full settings loader.
    extra = write(tmp_path / "b.toml", f'host = "127.0.0.1"\nadmin_port = 1\nchat_key = "{CHAT}"\nx = 1\n')
    assert read_acp_minimal(extra) is None
    partial = write(tmp_path / "c.toml", 'host = "127.0.0.1"\nadmin_port = 18766\n')
    assert read_acp_minimal(partial) is None
    with pytest.raises(ValueError):  # no admin fallback for a bad chat key
        Settings.from_file(partial)
    for body in (
        f'host = "localhost"\nadmin_port = 18766\nchat_key = "{CHAT}"\n',
        f'host = "127.0.0.1"\nadmin_port = "18766"\nchat_key = "{CHAT}"\n',
        f'host = "127.0.0.1"\nadmin_port = true\nchat_key = "{CHAT}"\n',
        f'host = "127.0.0.1"\nadmin_port = 70000\nchat_key = "{CHAT}"\n',
        'host = "127.0.0.1"\nadmin_port = 18766\nchat_key = ""\n',
        'host = "127.0.0.1"\nadmin_port = 18766\nchat_key = "short"\n',
        f'host = "127.0.0.1"\nadmin_port = 18766\nchat_key = "{CHAT}é"\n',
        f'host = "127.0.0.1"\nadmin_port = 18766\nchat_key = 12\n',
    ):
        with pytest.raises(ValueError):
            read_acp_minimal(write(tmp_path / "d.toml", body))
    with pytest.raises(ValueError):  # duplicate key is a TOML error
        read_acp_minimal(
            write(tmp_path / "e.toml", f'host = "127.0.0.1"\nadmin_port = 1\nadmin_port = 2\nchat_key = "{CHAT}"\n')
        )


async def test_main_uses_chat_mode_for_minimal_and_full_but_legacy_for_old(tmp_path, monkeypatch):
    import sys

    from dot_bridge import paseo_acp as acp

    seen = []

    def fake_client(port, key, transport=None, *, chat=False):
        seen.append((port, key, chat))
        raise ValueError

    monkeypatch.setattr(acp, "client", fake_client)
    minimal = write(tmp_path / "m.toml", f'host = "127.0.0.1"\nadmin_port = 18766\nchat_key = "{CHAT}"\n')
    monkeypatch.setattr(sys, "argv", ["acp", "--config", str(minimal)])
    with pytest.raises(ValueError):
        await acp.main()
    full = make_settings(tmp_path)
    monkeypatch.setattr(acp.Settings, "from_file", lambda _: full)
    monkeypatch.setattr(sys, "argv", ["acp", "--config", str(tmp_path / "full.toml")])
    with pytest.raises(ValueError):
        await acp.main()
    legacy = make_settings(tmp_path, chat_key=None)
    monkeypatch.setattr(acp.Settings, "from_file", lambda _: legacy)
    with pytest.raises(ValueError):
        await acp.main()
    assert seen == [(18766, CHAT, True), (8766, CHAT, True), (8766, legacy.api_key, False)]


async def test_legacy_client_is_unchanged():
    seen = []

    def send(req):
        seen.append(req)
        return httpx.Response(200, json={})

    from dot_bridge.paseo_acp_queue import request

    async with client(19123, "k", httpx.MockTransport(send)) as http:
        await request(http, "/bat_x", turn=TURN)
    assert str(seen[0].url) == "http://127.0.0.1:19123/api/batches/bat_x"
    assert "x-dot-turn" not in seen[0].headers
    async with client(19123, "k", httpx.MockTransport(send), chat=True) as http:
        await request(http, "/bat_x", turn=TURN)
    assert str(seen[1].url) == "http://127.0.0.1:19123/api/chat/batches/bat_x"
    assert seen[1].headers["x-dot-turn"] == TURN
