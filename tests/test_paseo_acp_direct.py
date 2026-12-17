"""Direct send (default) and --confirm: one flow without a confirmation window, one with the three buttons."""

import io
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from dot_bridge import paseo_acp as acp
from dot_bridge import paseo_acp_text as text
from dot_bridge.paseo_acp_queue import client

BATCH = "bat_" + "b" * 16
TASK = "tsk_" + "c" * 16


def rpc(method, rid=None, **params):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        msg["id"] = rid
    return json.dumps(msg, ensure_ascii=False).encode() + b"\n"


def lines(output):
    return [json.loads(line) for line in output.getvalue().splitlines()]


def receipt(request, answer="확인"):
    return httpx.Response(
        200,
        json={
            "request_id": json.loads(request.content or "{}").get("request_id"),
            "batch_id": BATCH,
            "tasks": [{
                "batch_id": BATCH, "task_id": TASK, "status": "completed", "result": {"answer": answer},
                "persistent": {"reported": "standard"}, "sources": [], "unverified": [],
            }],
        },
    )


def question(body, lang="ko"):
    opening, closing = text.BOUNDARIES[lang][0]
    return [{"type": "text", "text": f"{opening}\n{body}\n{closing}"}]


def new(http, out, lang, confirm):
    adapter = acp.Adapter(http, out, lang, confirm)
    adapter.receive(rpc("initialize", 1, protocolVersion=1))
    adapter.receive(rpc("session/new", 2))
    return adapter, lines(out)[-1]["result"]["sessionId"]


def completed(request, answer="42", sources=(), unverified=(), state="completed"):
    return httpx.Response(
        200,
        json={
            "request_id": json.loads(request.content or "{}").get("request_id"),
            "batch_id": BATCH,
            "tasks": [{
                "batch_id": BATCH, "task_id": TASK, "status": state,
                "result": {"answer": answer} if state == "completed" else None,
                "persistent": {"reported": "standard"}, "sources": list(sources), "unverified": list(unverified),
                **({"latest_progress": "x"} if state == "running" else {}),
            }],
        },
    )


async def run_direct(lang, handler, body="17+25?"):
    out = io.BytesIO()
    async with client(19123, "fake", httpx.MockTransport(handler)) as http:
        adapter, sid = new(http, out, lang, False)
        adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=question(body, lang)))
        await adapter.active[sid]
    shown = [
        json.loads(raw)["params"]["update"]["content"]["text"].rstrip("\n")
        for raw in out.getvalue().splitlines()
        if json.loads(raw).get("method") == "session/update"
    ]
    asked = [m for m in map(json.loads, out.getvalue().splitlines()) if m.get("method") == "session/request_permission"]
    return shown, asked, adapter, sid


@pytest.mark.parametrize("lang", text.LANGS)
async def test_direct_send_shows_the_receipt_then_only_the_answer(lang):
    store = []

    def send(request):
        store.append(request)
        return completed(request)

    shown, asked, _, _ = await run_direct(lang, send)
    assert asked == []
    assert shown == [text.ACCEPTED[lang].format(batch=BATCH), "42"]
    assert [r.method for r in store] == ["POST", "GET"]


@pytest.mark.parametrize("lang", text.LANGS)
async def test_the_working_line_appears_once_however_long_it_takes(lang):
    calls = []

    def send(request):
        calls.append(request)
        done = sum(r.method == "GET" for r in calls) >= 3
        return completed(request, state="completed" if done else ("running" if request.method == "GET" else "queued"))

    from dot_bridge import paseo_acp_queue as queue

    out = []
    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        await queue.Session(lang=lang).run(http, "17+25?", out.append, interval=0.001)
    assert out == [text.ACCEPTED[lang].format(batch=BATCH), text.WORKING[lang], "42"]


@pytest.mark.parametrize("lang", text.LANGS)
async def test_sources_and_unverified_appear_only_when_present(lang):
    plain, _, _, _ = await run_direct(lang, lambda r: completed(r))
    assert not any("mode" in line or "sources" in line.lower() or "unverified" in line.lower() for line in plain)
    rich, _, _, _ = await run_direct(lang, lambda r: completed(r, sources=["Official page"], unverified=["Date"]))
    answer = rich[-1]
    assert answer.startswith("42\n" + text.TEXT[lang]["sources_title"] + "\n- Official page")
    assert text.TEXT[lang]["unverified_title"] + "\n- Date" in answer
    assert "mode" not in answer


@pytest.mark.parametrize("lang", text.LANGS)
async def test_an_answer_cannot_become_a_link_a_tag_or_a_fence(lang):
    nasty = "[x](javascript:1) <b>y</b> https://a.example www.b.example me@c.example `z`"
    shown, _, _, _ = await run_direct(lang, lambda r: completed(r, answer=nasty.replace("https://", "see ")))
    answer = shown[-1]
    for bad in ("](", "<b>", "@", "`", "www."):
        assert bad not in answer


@pytest.mark.parametrize("lang", text.LANGS)
@pytest.mark.parametrize(
    "body,reason",
    [
        ('chat_key = "abcdefghijklmnopqrstuvwxyz0123456789ABCDEFG"', "reject_secret"),
        ("읽어 줘 C:/Users/someone/file.txt", "reject_path"),
        ("see user@example.org password: hunter2hunter2", "reject_secret"),
        ("x" * 32001, "reject_length"),
        ("a" + chr(27) + "b", "reject_format"),
    ],
)
async def test_checks_still_block_a_direct_send_with_one_plain_reason(lang, body, reason):
    store = []
    shown, asked, adapter, sid = await run_direct(lang, lambda r: store.append(r) or completed(r), body)
    assert store == [] and asked == []
    assert shown == [text.TEXT[lang][reason]]
    assert not adapter.sessions[sid].turns


@pytest.mark.parametrize("lang", text.LANGS)
async def test_a_shape_problem_keeps_the_block_message(lang):
    out = io.BytesIO()
    adapter, sid = new(None, out, lang, False)
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=[{"type": "text", "text": "a"}, {"type": "image"}]))
    await adapter.active[sid]
    assert text.TEXT[lang]["reject"] in out.getvalue().decode()


@pytest.mark.parametrize("lang", text.LANGS)
async def test_confirm_mode_keeps_the_three_buttons(lang):
    out = io.BytesIO()
    adapter, sid = new(None, out, lang, True)
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=question("17+25?", lang)))
    await __import__("asyncio").sleep(0)
    request = lines(out)[-1]
    assert request["method"] == "session/request_permission"
    assert [c["optionId"] for c in request["params"]["options"]] == ["local", "send", "deny"]
    assert [c["kind"] for c in request["params"]["options"]] == ["allow_once", "allow_once", "reject_once"]
    adapter.receive(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                                "result": {"outcome": {"outcome": "selected", "optionId": "deny"}}}).encode())
    await adapter.active[sid]


def test_confirm_flag_parsing_keeps_old_short_forms():
    base = ["--config", "C:/x.toml"]
    assert acp.resolve_full(base) == (Path("C:/x.toml"), "ko", True, False, False)
    assert acp.resolve_full(base + ["--confirm"])[4] is True
    assert acp.resolve_full(base + ["--confir"])[4] is True
    assert acp.resolve_full(["--chat-only", "--confirm", "--lang", "en", *base]) == (Path("C:/x.toml"), "en", True, True, True)
    # older short forms of --config still mean --config
    for short in ("--c", "--co", "--con", "--conf", "--confi"):
        config, _, ok, _, confirm = acp.resolve_full([short, "C:/y.toml"])
        assert ok and config == Path("C:/y.toml") and confirm is False, short
    # a flag takes no value, and a mixed form is refused without echo
    assert acp.resolve_full(base + ["--confirm=1"])[2] is False
    assert acp.resolve_full(base + ["--confirmx"])[2] is False
    assert acp.resolve_all(base + ["--confirm"]) == (Path("C:/x.toml"), "ko", True, False)


@pytest.mark.parametrize("lang", text.LANGS)
def test_help_names_the_confirm_option(lang):
    assert "--confirm" in text.TEXT[lang]["help"]


def test_real_stdio_help_runs_with_the_new_option():
    root = Path(__file__).resolve().parents[1] / "src"
    code = "import runpy, sys\nsys.path.insert(0, sys.argv.pop(1))\nrunpy.run_module('dot_bridge.paseo_acp', run_name='__main__')\n"
    proc = subprocess.run([sys.executable, "-I", "-c", code, str(root), "--help", "--lang", "en"],
                          capture_output=True, timeout=30, check=True)
    assert b"--confirm" in proc.stdout
