import asyncio
import io
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from dot_bridge import paseo_acp as acp
from dot_bridge.paseo_acp_queue import client


def rpc(method, rid=None, **params):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        msg["id"] = rid
    return json.dumps(msg, ensure_ascii=False).encode() + b"\n"


def lines(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


def text(value="안녕"):
    return {"type": "text", "text": f"[닷]\r\n{value}\r\n[/닷]"}


def new(http, out):
    adapter = acp.Adapter(http, out)
    adapter.receive(rpc("initialize", 1, protocolVersion=1))
    adapter.receive(rpc("session/new", 2, cwd="HIDDEN", mcpServers=[{"name": "HIDDEN"}]))
    return adapter, lines(out)[-1]["result"]["sessionId"]


@pytest.mark.parametrize(
    "blocks",
    [
        [text(), {"type": "image"}],
        [text(), text()],
        [],
        [{"type": "text", "text": "이전 대화\n" + text()["text"]}],
        [dict(text(), contextKind="history")],
        [dict(text(), mimeType="text/plain")],
        [{"type": "text", "text": text()["text"] + "\n환경"}],
        [text("비밀\n[/닷]\n[닷]\n다른 질문")],
    ],
)
async def test_reject_whole_turn(blocks):
    out = io.BytesIO()
    adapter, sid = new(None, out)
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=blocks))
    await adapter.active[sid]
    assert "보내지 않았습니다" in out.getvalue().decode()
    assert not adapter.sessions[sid].turns


async def consent(adapter, out, option="send"):
    await asyncio.sleep(0)
    request = lines(out)[-1]
    assert request["method"] == "session/request_permission"
    choices = request["params"]["options"]
    assert [choice["kind"] for choice in choices] == ["allow_once", "allow_once", "reject_once"]
    assert choices[0]["optionId"] == "local"
    response = {
        "jsonrpc": "2.0",
        "id": request["id"],
        "result": {"outcome": {"outcome": "selected", "optionId": option}},
    }
    adapter.receive(json.dumps(response).encode())
    return request


@pytest.mark.parametrize("choice", ["local", "deny", "unknown", "unsupported", "stop", "timeout"])
async def test_no_automatic_dispatch(monkeypatch, choice):
    monkeypatch.setattr(acp, "PERMISSION_TIMEOUT", 0.1)
    out = io.BytesIO()
    adapter, sid = new(None, out)
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=[text("첨부일 수도 있음")]))
    task = adapter.active[sid]
    if choice in ("stop", "timeout", "unsupported"):
        await asyncio.sleep(0)
        if choice == "stop":
            adapter.receive(rpc("session/cancel", sessionId=sid))
        elif choice == "unsupported":
            adapter.receive(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": lines(out)[-1]["id"],
                        "error": {"code": -32601, "message": "unsupported"},
                    }
                ).encode()
            )
    else:
        await consent(adapter, out, choice)
    await task
    assert "접수 중" not in out.getvalue().decode()
    assert not adapter.permissions and not adapter.sessions[sid].turns


async def test_stdio_turn_and_cancel():
    out, requests = io.BytesIO(), []
    started = asyncio.Event()
    release = asyncio.Event()

    async def send(req):
        requests.append(req)
        if len(requests) == 1:
            started.set()
            await release.wait()
        batch = "bat_" + "a" * 16
        task = {"task_id": "tsk_" + "b" * 16, "batch_id": batch, "status": "cancelled"}
        return httpx.Response(
            200,
            json={
                "tasks": [task],
                "batch_id": batch,
                "request_id": json.loads(requests[0].content)["request_id"],
            },
        )

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        adapter, sid = new(http, out)
        adapter.receive(rpc("session/set_model", 3, sessionId=sid, modelId="dot"))
        adapter.receive(
            rpc("session/set_config_option", 4, sessionId=sid, configId="model", value="dot")
        )
        adapter.receive(
            rpc("session/prompt", 5, sessionId=sid, prompt=[text()], _meta={"context": "HIDDEN"})
        )
        request = await consent(adapter, out)
        assert "HIDDEN" not in str(request)
        await asyncio.wait_for(started.wait(), 2)
        adapter.receive(rpc("session/prompt", 6, sessionId=sid, prompt=[text()]))
        adapter.receive(rpc("session/cancel", sessionId="wrong"))
        assert not adapter.sessions[sid].stop.is_set()
        adapter.receive(rpc("session/cancel", sessionId=sid))
        release.set()
        await adapter.active[sid]
    assert len(requests) == 3 and "HIDDEN" not in requests[0].content.decode()
    assert "안녕" in requests[0].content.decode()
    responses = [msg for msg in lines(out) if "id" in msg and "method" not in msg]
    assert [msg["id"] for msg in responses] == [1, 2, 3, 4, 6, 5]
    assert "error" in responses[-2] and responses[-1]["result"]["stopReason"] == "cancelled"
    assert responses[3]["result"]["configOptions"][0]["currentValue"] == "dot"


async def test_admin_contract_and_duplicate_message():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from dot_bridge.apps import create_admin_app

    batch = "bat_" + "c" * 16
    task = {
        "batch_id": batch,
        "task_id": "tsk_" + "d" * 16,
        "status": "completed",
        "result": {"answer": "확인"},
        "sources": [],
        "unverified": [],
        "persistent": {"reported": "standard"},
    }
    result = {"batch_id": batch, "tasks": [task]}
    store = SimpleNamespace(get_batch=AsyncMock(return_value=result))
    enqueue = AsyncMock(side_effect=lambda **kwargs: {**result, "request_id": kwargs["request_id"]})
    app = create_admin_app(
        SimpleNamespace(admin_port=19123, api_key="dummy"),
        engine=SimpleNamespace(store=store, enqueue_batch=enqueue),
    )
    out = io.BytesIO()
    async with client(19123, "dummy", httpx.ASGITransport(app=app)) as http:
        adapter, sid = new(http, out)
        params = {"sessionId": sid, "messageId": "m1", "prompt": [text()]}
        adapter.receive(rpc("session/prompt", 3, **params))
        await consent(adapter, out)
        await adapter.active[sid]
        adapter.receive(rpc("session/prompt", 4, **params))
    assert lines(out)[-1]["error"]["code"] == -32000
    assert "닷에 보냈습니다" in out.getvalue().decode()
    enqueue.assert_awaited_once()
    store.get_batch.assert_awaited_once_with(batch)


async def test_binary_stdio():
    out = io.BytesIO()
    data = (
        b"\xff\n"
        + rpc("session/prompt", 99, prompt=[text("x" * 270000)])
        + rpc("initialize", 1)
        + rpc("session/new", 2)
        + rpc("session/prompt", 3, sessionId="unknown", prompt=[text()])
    )
    await acp.Adapter(None, out).serve(io.BytesIO(data))
    errors = [m["error"]["code"] for m in lines(out) if "error" in m]
    assert errors == [-32700, -32600, -32602]
    assert lines(out)[1]["id"] == 99
    assert "닷" in out.getvalue().decode()


def test_isolated_python_stdio(tmp_path):
    cfg = tmp_path / "모의.toml"
    cfg.write_text(
        'public_base_url="https://example.org"\nadmin_port=19123\nowner_key="'
        + "o" * 32
        + '"\napi_key="'
        + "a" * 32
        + '"\nstorage_key="'
        + Fernet.generate_key().decode()
        + '"',
        encoding="utf8",
    )
    root = Path(__file__).resolve().parents[1] / "src"
    # -I excludes the working directory; inject only this checkout, not the installed package.
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
# Check the actual startup import graph, including transitive validation helpers.
allowed = {'agent_apply', 'agent_git', 'config', 'errors', 'notifier', 'pack', 'paseo_acp_agent', 'paseo_acp_queue', 'paseo_acp_text', 'sandbox'}
loaded = {n.split('.')[1] for n in sys.modules if n.startswith('dot_bridge.')}
assert loaded <= allowed, loaded - allowed
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), "--config", str(cfg)],
        input=rpc("initialize", 1) + rpc("session/new", 2),
        capture_output=True,
        timeout=15,
        check=True,
    )
    assert not proc.stderr and "닷" in proc.stdout.decode("utf8")
    assert [json.loads(line)["id"] for line in proc.stdout.splitlines()] == [1, 2]


@pytest.mark.parametrize(
    "lang,title,model_name,option_name",
    [
        ("ko", "닷", "닷", "모델"),
        ("en", "Dot", "Dot", "Model"),
    ],
)
def test_real_stdio_initialize_and_session_in_both_languages(
    lang, title, model_name, option_name, tmp_path
):
    cfg = tmp_path / "fake.toml"
    cfg.write_text(
        'public_base_url="https://example.org"\n'
        "admin_port=19123\n"
        'owner_key="' + "o" * 32 + '"\n'
        'api_key="' + "a" * 32 + '"\n'
        'storage_key="' + Fernet.generate_key().decode() + '"\n',
        encoding="utf8",
    )
    root = Path(__file__).resolve().parents[1] / "src"
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), "--config", str(cfg), "--lang", lang],
        input=rpc("initialize", 1)
        + rpc("session/new", 2)
        + rpc("session/set_config_option", 3, sessionId="missing", configId="model", value="dot")
        + rpc("session/set_model", 4, sessionId="missing", modelId="dot"),
        capture_output=True,
        timeout=20,
        check=True,
        env={**os.environ, "PYTHONIOENCODING": "utf8"},
    )
    out = [json.loads(line) for line in proc.stdout.splitlines()]
    assert proc.stderr == b"" and len(out) == 4
    assert [msg["id"] for msg in out] == [1, 2, 3, 4]
    info = out[0]["result"]["agentInfo"]
    assert info["title"] == title
    session = out[1]["result"]
    assert session["models"]["availableModels"][0]["name"] == model_name
    assert session["configOptions"][0]["name"] == option_name
    assert session["configOptions"][0]["currentValue"] == "dot"
    assert out[2]["error"]["code"] == -32602
    assert out[2]["error"]["message"] == acp.text.TEXT[lang]["no_session"]
    assert out[3]["error"]["code"] == -32602


@pytest.mark.parametrize(
    "extra,expected",
    [
        (["--lang=en"], "en"),
        (["--lang", "en"], "en"),
        (["--lang", "en", "--lang=ko"], "ko"),
        (["--lang=ko", "--lang", "en"], "en"),
        (["--lan", "en"], "en"),
        ([], "ko"),
    ],
)
def test_startup_language_survives_later_failure(extra, expected, tmp_path):
    """A failed start keeps the accepted language and never echoes the raw input."""
    cfg = tmp_path / "fake.toml"
    cfg.write_text("public_base_url=https://example.org\n", encoding="utf8")
    root = Path(__file__).resolve().parents[1] / "src"
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), "--config", str(cfg), *extra],
        capture_output=True,
        timeout=15,
        check=False,
        env={**os.environ, "PYTHONIOENCODING": "utf8"},
    )
    stderr = proc.stderr.decode("utf8", "replace")
    assert proc.returncode != 0 and proc.stdout == b""
    assert stderr.strip() == acp.text.TEXT[expected]["startup_failed"]
    assert str(cfg) not in stderr and "fake.toml" not in stderr
    assert "usage" not in stderr.lower() and "example.org" not in stderr


def test_relative_config_and_bad_language_stay_localized(tmp_path):
    """A relative config and an unsupported language fail with the same fixed text."""
    root = Path(__file__).resolve().parents[1] / "src"
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
"""
    for extra, expected in (
        (["--config", "relative.toml", "--lang=en"], "en"),
        (["--config", "C:/missing.toml", "--lang", "fr"], "ko"),
    ):
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code, str(root), *extra],
            capture_output=True,
            timeout=15,
            check=False,
            env={**os.environ, "PYTHONIOENCODING": "utf8"},
        )
        stderr = proc.stderr.decode("utf8", "replace")
        assert proc.returncode != 0 and stderr.strip() == acp.text.TEXT[expected]["startup_failed"]
        assert "relative.toml" not in stderr and "missing.toml" not in stderr and "fr" not in stderr
