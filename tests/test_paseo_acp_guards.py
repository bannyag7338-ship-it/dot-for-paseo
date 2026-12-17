import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest

from dot_bridge import paseo_acp as acp
from dot_bridge import paseo_acp_queue as queue


@pytest.mark.parametrize(
    "unsafe",
    [
        "DOT_BRIDGE_SMTP_PASSWORD=가짜값",
        "https://user:pass@example.org/test",
        "HTTP://user%40host@example.org",
    ],
)
def test_credentials(unsafe):
    with pytest.raises(ValueError):
        queue.message(unsafe, None)
    with pytest.raises(ValueError):
        queue.message("질문", ("이전", unsafe))


@pytest.mark.parametrize(
    "unsafe",
    [
        "DOT_BRIDGE_SMTP_PASSWORD=가짜값",
        "my_token=1",
        "x-password=1",
        "password=1",
    ],
)
def test_secret_prefixes(unsafe):
    with pytest.raises(ValueError):
        queue.message(unsafe, None)


def test_plain_prose_allowed():
    assert "날씨" in queue.message("오늘 날씨 어때요? token 얘기만 해줘", None)


def test_hyphen_repeat_scan_is_linear():
    text = ("a-" * 16000)[:32000]
    started = time.perf_counter()
    assert queue.SECRET.search(text) is None
    assert time.perf_counter() - started < 1


@pytest.mark.parametrize(
    "unsafe",
    [
        "john.doe+paseo@example.com",
        "메일 john@example.org 로 보내줘",
        "?email=a@b.co.kr",
        "mail me at A_B@Sub.Example.org.",
        "x@y.z",
    ],
)
def test_email_addresses_rejected(unsafe):
    with pytest.raises(ValueError):
        queue.message(unsafe, None)


@pytest.mark.parametrize(
    "safe",
    [
        "https://example.org/@team/users/42",
        "https://github.com/paseo/@me",
        '"@team 이라고 부르자"',
        "오늘 날씨 어때요 token 얘기만",
    ],
)
def test_profile_urls_and_prose_allowed(safe):
    assert queue.message(safe, None)


def test_at_sign_runs_stay_linear():
    for text in ("@" * 32000, "a@" * 16000, ("a-" * 16000)[:32000]):
        started = time.perf_counter()
        assert queue.SECRET.search(text) is None
        assert time.perf_counter() - started < 1


def test_previous_quotes_and_long_answer():
    text = 'return "ok"'
    assert text in queue.message("again", ("first", text))
    answer = "답" * 31990
    result = {
        "result": {"answer": answer},
        "persistent": {"reported": "unknown"},
        "sources": [],
        "unverified": [],
    }
    assert answer in queue.render(result)[1]
    assert "생략" in queue.message("again", ("first", answer))


@pytest.mark.parametrize(
    "command", ["  \n재조회 bat_0123456789abcdef", "재조회", "재조회\nfoo", "재조회:foo"]
)
async def test_lookup_never_creates(command):
    out = []
    await queue.Session().run(None, command, out.append)
    assert "재조회" in out[-1]


@pytest.mark.parametrize("host", ["localhost", "::1"])
async def test_no_host_substitution(monkeypatch, host, tmp_path):
    monkeypatch.setattr(sys, "argv", ["acp", "--config", str(tmp_path / "fake.toml")])
    monkeypatch.setattr(acp.Settings, "from_file", lambda _: SimpleNamespace(host=host))
    factory = Mock()
    monkeypatch.setattr(acp, "client", factory)
    with pytest.raises(ValueError):
        await acp.main()
    factory.assert_not_called()


async def test_stop_budget(monkeypatch):
    assert queue.REQUEST_SECONDS * 3 < 10
    monkeypatch.setattr(queue, "REQUEST_SECONDS", 0.05)
    session = queue.Session()
    calls, out = [], []

    async def send(req):
        calls.append(req.method)
        if len(calls) == 1:
            import json

            batch = "bat_" + "a" * 16
            return httpx.Response(
                202,
                json={
                    "batch_id": batch,
                    "request_id": json.loads(req.content)["request_id"],
                    "tasks": [{"batch_id": batch, "task_id": "tsk_" + "b" * 16}],
                },
            )
        session.stop.set()
        await asyncio.Event().wait()

    async with queue.client(19123, "fake", httpx.MockTransport(send)) as http:
        await asyncio.wait_for(session.run(http, "안녕", out.append), 1)
    assert calls == ["POST", "GET", "POST", "GET"] and "미확정" in out[-1]


def test_no_user_environment():
    root = Path(__file__).resolve().parents[1] / "src"
    code = """
import sys
sys.path.insert(0,sys.argv[1])
from unittest.mock import patch
with patch('pathlib.Path.home',side_effect=RuntimeError):
    from dot_bridge.config import NotifySettings
    assert not NotifySettings(enabled=False).enabled
    assert NotifySettings(enabled=True, paseo_cli='C:/example/paseo.cmd').enabled
    try:
        NotifySettings(enabled=True)
    except ValueError:
        pass
    else:
        raise AssertionError('No executable available')
"""
    subprocess.run(
        [sys.executable, "-I", "-c", code, str(root)],
        env={k: os.environ[k] for k in ("SystemRoot",) if k in os.environ},
        check=True,
        timeout=15,
    )
