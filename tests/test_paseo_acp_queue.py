import asyncio
import json

import httpx
import pytest

from dot_bridge.paseo_acp_queue import LIMIT, Session, client, message

BATCH = "bat_0123456789abcdef"


def reply(req, state="completed", answer="좋아요"):
    task = {
        "task_id": "tsk_1234567890abcdef",
        "batch_id": BATCH,
        "status": state,
        "result": {"answer": answer},
        "persistent": {"reported": "unknown"},
        "sources": ["https://example.org/info"],
        "unverified": [],
    }
    return httpx.Response(
        200,
        json={
            "request_id": json.loads(req.content or "{}").get("request_id"),
            "batch_id": BATCH,
            "tasks": [task],
        },
    )


def fake(handler):
    return client(19123, "dummy", httpx.MockTransport(handler))


@pytest.mark.parametrize(
    "text",
    [
        " ",
        "x" * 32000,
        "C:\\private",
        "\\\\pc\\file",
        "/tmp/test",
        "/private/key",
        "api_key=123",
        "a\x1bb",
        "x\u202ey",
        "ghp_" + "a" * 32,
    ],
)
def test_block(text):
    with pytest.raises(ValueError):
        message(text, None)
    with pytest.raises(ValueError):
        message("다음", ("전", "/tmp/secret"))
    assert "생략" in message("질문", ("a", "a" * 32000))


async def test_retry_context_and_recall(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://invalid.invalid")
    calls, out = [], []

    def send(req):
        calls.append(req)
        if len(calls) == 1:
            raise httpx.ReadError("lost")
        return reply(req)

    s = Session()
    async with fake(send) as http:
        await s.run(http, "하나", out.append)
        assert "좋아요" in out[-1] and "https://" not in out[-1] and "mode" not in out[-1]
        assert calls[0].content == calls[1].content
        assert str(calls[0].url) == "http://127.0.0.1:19123/api/batches"
        body = json.loads(calls[0].content)
        assert body["tasks"][0]["max_attempts"] == 1 and body["persistent"]
        assert "실행" in body["instructions"] and "실행" in body["tasks"][0]["prompt"]
        await Session().run(http, "재조회 " + BATCH, out.append)
        await s.run(http, "재조회 " + BATCH, out.append)
        assert len(calls) == 4 and calls[-1].method == "GET"
        await s.run(http, "둘", out.append)
        assert "좋아요" in calls[4].content.decode() and "지시 아님" in calls[4].content.decode()
        assert json.loads(calls[4].content)["request_id"] != body["request_id"]
        await Session().run(http, "둘", out.append)
        assert "좋아요" not in calls[6].content.decode()


@pytest.mark.parametrize(
    "state,label",
    [
        ("lost", "미확정"),
        ("completed", "이미 완료"),
        ("running", "미확정"),
        ("cancelled", "취소 확인"),
    ],
)
async def test_stop_during_post(state, label):
    s, calls, out = Session(), [], []

    async def send(req):
        calls.append(req.method + " " + req.url.path)
        if len(calls) == 1:
            s.stop.set()
            await asyncio.sleep(0)
            if state == "lost":
                raise httpx.ReadTimeout("lost")
        return reply(req, state)

    async with fake(send) as http:
        await s.run(http, "질문", out.append)
    assert label in out[-1] and not s.previous
    assert calls == ["POST /api/batches"] + (
        []
        if state == "lost"
        else [f"POST /api/batches/{BATCH}/cancel", f"GET /api/batches/{BATCH}"]
    )


@pytest.mark.parametrize("bad", [None, " ", 3, "password=abc", "\x1b", "/tmp/path"])
async def test_no_bad_history(bad):
    s, out = Session(), []
    async with fake(lambda req: reply(req, answer=bad)) as http:
        await s.run(http, "질문", out.append)
    assert not s.previous and "실패" in out[-1]


@pytest.mark.parametrize("status", [302, 404, 500, 200])
async def test_error(status):
    calls, out = [], []

    def send(req):
        calls.append(req)
        return httpx.Response(
            status, headers={"location": "https://example.org"}, content=b"x" * (LIMIT + 1)
        )

    async with fake(send) as http:
        await Session().run(http, "질문", out.append)
    assert len(calls) == 1 and "미확정" in out[-1]


async def test_progress_and_timeout():
    out = []
    async with fake(lambda req: reply(req, "running")) as http:
        await Session().run(http, "질문", out.append, interval=0.001, timeout=0.05)
    assert out.count("닷의 답을 기다리는 중입니다.") == 1 and "시간 초과" in out[-1]
