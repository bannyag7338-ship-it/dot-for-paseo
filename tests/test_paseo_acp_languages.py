"""Korean/English parity for the ACP chat paths, using in-memory transports."""

import asyncio
import io
import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from dot_bridge import paseo_acp as acp
from dot_bridge import paseo_acp_queue as queue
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


def block(body, lang="ko"):
    opening, closing = text.BOUNDARIES[lang][0]
    return {"type": "text", "text": f"{opening}\r\n{body}\r\n{closing}"}


def new(out, lang="ko"):
    adapter = acp.Adapter(None, out, lang)
    adapter.receive(rpc("initialize", 1, protocolVersion=1))
    adapter.receive(rpc("session/new", 2))
    return adapter, lines(out)[-1]["result"]["sessionId"]


async def consent(adapter, out, option="send"):
    await asyncio.sleep(0)
    request = lines(out)[-1]
    assert request["method"] == "session/request_permission"
    choices = request["params"]["options"]
    assert [choice["optionId"] for choice in choices] == ["local", "send", "deny"]
    assert [choice["kind"] for choice in choices] == ["allow_once", "allow_once", "reject_once"]
    adapter.receive(
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": option}},
            }
        ).encode()
    )
    return request


def receipt(request, state="completed", answer="확인"):
    return httpx.Response(
        200,
        json={
            "request_id": json.loads(request.content or "{}").get("request_id"),
            "batch_id": BATCH,
            "tasks": [
                {
                    "batch_id": BATCH,
                    "task_id": TASK,
                    "status": state,
                    "result": {"answer": answer},
                    "persistent": {"reported": "standard"},
                    "sources": [],
                    "unverified": [],
                }
            ],
        },
    )


def recorder(store, answer):
    def send(request):
        store.append(request)
        return receipt(request, answer=answer)

    return send


@pytest.mark.parametrize("lang", text.LANGS)
@pytest.mark.parametrize(
    "blocks",
    [
        [],
        [{"type": "text", "text": "내용"}, {"type": "image"}],
        [{"type": "text", "text": "내용"}, {"type": "text", "text": "둘"}],
        [{"type": "text", "text": "문장\n둘째 줄"}],
        [{"type": "text", "text": "[닷]\n안쪽\n[dot]\n섞임\n[/dot]\n[/닷]"}],
        [{"type": "text", "text": "[dot]\n바깥\n[닷]\n안쪽\n[/닷]\n[/dot]"}],
        [{"type": "text", "text": "[닷]\n안\n[/닷]\n[닷]\n밖\n[/닷]"}],
        [{"type": "text", "text": "[dot]\n안\n[/dot]\n남는 글"}],
        [{"type": "text", "text": "[dot]\n안\n[/dot]\n[dot]\n둘\n[/dot]"}],
        [{"type": "text", "text": "[닷]\n[dot]\nquestion\n[/닷]"}],
        [{"type": "text", "text": "[dot]\n[닷]\nquestion\n[/dot]"}],
        [{"type": "text", "text": "[닷]\nquestion\n[/dot]\n[/닷]"}],
        [{"type": "text", "text": "[dot]\nquestion\n[/닷]\n[/dot]"}],
        [{"type": "text", "text": "[닷]\nquestion\n[/닷]\n[/닷]"}],
        [{"type": "text", "text": "[dot]\nquestion\n[/dot]\n[/dot]"}],
        [{"type": "text", "text": "[닷]\n[닷]\nquestion\n[/닷]"}],
        [{"type": "text", "text": "[dot]\nquestion\n[/dot]\n[/닷]"}],
    ],
)
async def test_boundaries_and_shapes(lang, blocks):
    with pytest.raises(ValueError):
        acp.extract(blocks, lang)
    out = io.BytesIO()
    adapter, sid = new(out, lang)
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=blocks))
    await adapter.active[sid]
    assert text.TEXT[lang]["reject"] in out.getvalue().decode()
    assert not adapter.sessions[sid].turns


@pytest.mark.parametrize("lang", text.LANGS)
async def test_one_line_without_markers_is_a_question(lang, monkeypatch):
    monkeypatch.setattr(acp, "PERMISSION_TIMEOUT", 0.05)
    out = io.BytesIO()
    adapter, sid = new(out, lang)
    adapter.receive(
        rpc("session/prompt", 3, sessionId=sid, prompt=[{"type": "text", "text": "한 줄"}])
    )
    await adapter.active[sid]
    assert text.TEXT[lang]["no_consent"] in out.getvalue().decode()


@pytest.mark.parametrize("lang", text.LANGS)
async def test_korean_boundaries_work_in_both_modes(lang):
    out = io.BytesIO()
    adapter, sid = new(out, lang)
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=[block("본문")]))
    await consent(adapter, out, "local")
    await adapter.active[sid]
    assert not adapter.sessions[sid].turns


@pytest.mark.parametrize("lang", text.LANGS)
async def test_stray_dot_markers_are_text(lang):
    """A [dot] line that no mode wraps must stay a one-line text question."""
    out = io.BytesIO()
    adapter, sid = new(out, lang)
    adapter.receive(
        rpc("session/prompt", 3, sessionId=sid, prompt=[{"type": "text", "text": "[dot] 안녕"}])
    )
    if lang == "en":
        await adapter.active[sid]
        assert text.TEXT["en"]["reject"] in out.getvalue().decode()
    else:
        await consent(adapter, out, "local")
        await adapter.active[sid]
    assert not adapter.sessions[sid].turns


@pytest.mark.parametrize("choice", ["local", "deny", "unknown"])
async def test_choice_never_dispatches(choice):
    out = io.BytesIO()
    adapter, sid = new(out, "en")
    adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=[block("check this", "en")]))
    await consent(adapter, out, choice)
    await adapter.active[sid]
    assert text.TEXT["en"]["no_consent"] in out.getvalue().decode()


@pytest.mark.parametrize("lang", text.LANGS)
async def test_preview_equals_sent_body(lang):
    store = []
    out = io.BytesIO()
    adapter, sid = new(out, lang)
    seen = {}

    async def send(request):
        store.append(request)
        return receipt(request, answer="확인")

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        adapter.http = http
        adapter.receive(
            rpc("session/prompt", 3, sessionId=sid, prompt=[block("코드가 맞나요", lang)])
        )
        request = await consent(adapter, out)
        seen["preview"] = request["params"]["toolCall"]["content"][0]["content"]["text"]
        await adapter.active[sid]
    body = json.loads(store[0].content)
    header = body["instructions"] + "\n" + text.TEXT[lang]["question_header"] + "\n"
    assert seen["preview"] == body["tasks"][0]["prompt"]
    assert body["tasks"][0]["prompt"].startswith(header)
    assert body["tasks"][0]["prompt"].endswith("코드가 맞나요")
    assert body["title"] == text.NAME[lang] and body["persistent"]
    assert "확인" in out.getvalue().decode() and "mode:" not in out.getvalue().decode()


@pytest.mark.parametrize("lang", text.LANGS)
async def test_status_command_and_word_are_local(lang):
    """A lookup line is parsed once and never dispatched in either mode."""
    store = []
    async with client(19123, "fake", httpx.MockTransport(recorder(store, "확인"))) as http:
        session = queue.Session(lang=lang)
        out = []
        for command in ("/status bat_0123456789abcdef", "재조회 " + BATCH, "/status"):
            await session.run(http, command, out.append)
        assert not store
        assert out == [
            text.TEXT[lang]["lookup_missing"],
            text.TEXT[lang]["lookup_missing"],
            text.TEXT[lang]["lookup_id_missing"],
        ]


@pytest.mark.parametrize(
    "command",
    ["재조회", "재조회:foo", "재조회\nfoo", "/stat", "/statusx bat_0123456789abcdef", "/"],
)
async def test_mistyped_commands_are_not_dispatched(command):
    store = []
    async with client(19123, "fake", httpx.MockTransport(recorder(store, "확인"))) as http:
        out = []
        await queue.Session().run(http, command, out.append)
    assert not store


async def test_turn_text_parity():
    """Same state transition: both languages dispatch once with their own wording."""
    results = {}
    for lang in text.LANGS:
        store, out = [], []
        async with client(19123, "fake", httpx.MockTransport(recorder(store, "확인"))) as http:
            session = queue.Session(lang=lang)
            await session.run(http, "질문", out.append)
            assert [request.method for request in store] == ["POST", "GET"]
            body = json.loads(store[0].content)
            results[lang] = (session.previous, out, body)
    for lang in text.LANGS:
        previous, out, body = results[lang]
        assert previous[0] == "질문"
        assert out[0] == text.ACCEPTED[lang].format(batch=BATCH)
        assert out[1] == "확인"
        assert body["tasks"][0]["title"] == text.TASK_TITLE[lang]


@pytest.mark.parametrize("lang", text.LANGS)
async def test_lookup_after_turn_is_read_only(lang):
    calls, out = [], []
    sessions = {lang: queue.Session(lang=lang)}
    async with client(19123, "fake", httpx.MockTransport(recorder(calls, "확인"))) as http:
        await sessions[lang].run(http, "질문", out.append)
        command = "/status " + BATCH if lang == "en" else "재조회 " + BATCH
        await sessions[lang].run(http, command, out.append)
    assert [request.method for request in calls] == ["POST", "GET", "GET"]
    assert out[-1] == "확인"


@pytest.mark.parametrize("lang", text.LANGS)
async def test_retry_keeps_one_message_and_reports_duplicate_hint(lang):
    calls, out = [], []

    def send(request):
        calls.append(request)
        if len(calls) == 1:
            raise httpx.ReadError("lost")
        return receipt(request, answer="확인")

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        await queue.Session(lang=lang).run(http, "질문", out.append)
    posts = [calls[0], calls[1]]
    assert [call.method for call in calls] == ["POST", "POST", "GET"]
    assert posts[0].content == posts[1].content
    assert out[0] == text.ACCEPTED[lang].format(batch=BATCH)


@pytest.mark.parametrize("lang", text.LANGS)
async def test_unconfirmed_submission_warns_about_duplicates(lang):
    out = []

    def send(request):
        return httpx.Response(500, headers={"location": "https://example.org"})

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        await queue.Session(lang=lang).run(http, "질문", out.append)
    assert text.DUPLICATE_HINT[lang] in out[-1]


@pytest.mark.parametrize("lang", text.LANGS)
async def test_failure_and_lookup_error_are_localized(lang, monkeypatch):
    out = []
    async with client(19123, "fake", httpx.MockTransport(recorder([], "확인"))) as http:
        session = queue.Session(lang=lang)
        await session.run(http, "질문", out.append)
        calls = []

        def send(request):
            calls.append(request)
            return httpx.Response(503)

        async with client(19123, "bad", httpx.MockTransport(send)) as broken:
            await session.run(broken, "재조회 " + BATCH, out.append)
    assert text.TEXT[lang]["request_failed"] in out[-1]
    assert text.RECALL_HINT[lang] in out[-1]


@pytest.mark.parametrize("lang", text.LANGS)
def test_no_middle_dots_and_balanced_catalogue(lang):
    catalogue = text.TEXT[lang]
    assert set(text.TEXT["ko"]) == set(text.TEXT["en"])
    assert not any("·" in value for value in catalogue.values())
    assert all(value for value in catalogue.values())


@pytest.mark.parametrize("lang", text.LANGS)
def test_confirm_title_is_short_and_plain(lang):
    title = text.TEXT[lang]["confirm_title"]
    assert title == {"ko": "닷에 보낼 내용입니다. 보낼까요?", "en": "This is what will be sent to Dot. Send it?"}[lang]


def test_no_network_and_isolated_start(tmp_path):
    """The module still starts with only the ACP config and no listener."""
    cfg = tmp_path / "fake.toml"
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
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
loaded = {n.split('.')[1] for n in sys.modules if n.startswith('dot_bridge.')}
assert 'webhooks' not in loaded and 'apps' not in loaded, loaded
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), "--config", str(cfg)],
        input=rpc("initialize", 1) + rpc("session/new", 2),
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf8", "replace")
    assert not proc.stderr


@pytest.mark.parametrize("lang", text.LANGS)
def test_extract_one_line_and_wrapped(lang):
    """Plain one line passes (a foreign [dot] stays text in Korean); wrapping is exact."""
    assert acp.extract([{"type": "text", "text": "한 줄"}], lang) == "한 줄"
    assert acp.extract([block("본문", lang)], lang) == "본문"
    assert acp.extract([block("본문", "ko")], lang) == "본문"
    for bad in ("[닷] 한 줄", "[/닷]", "[닷]\n[닷]\n안\n[/닷]\n[/닷]"):
        with pytest.raises(ValueError):
            acp.extract([{"type": "text", "text": bad}], lang)
    korean = acp.extract([{"type": "text", "text": "[dot] 안녕"}], "ko")
    assert korean == "[dot] 안녕"
    with pytest.raises(ValueError):
        acp.extract([{"type": "text", "text": "[dot] 안녕"}], "en")


BAD_STATES = ["no_consent", "paused", "", None, 3, True, ["running"], {"a": 1}, "Running"]


@pytest.mark.parametrize("lang", text.LANGS)
@pytest.mark.parametrize("bad", BAD_STATES)
async def test_unknown_state_is_a_failed_result_not_wording(lang, bad):
    """First poll: nothing is shown as progress, nothing resent, no history."""
    calls, out = [], []

    def send(request):
        calls.append(request)
        return receipt(request, state=bad)

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        session = queue.Session(lang=lang)
        await session.run(http, "질문", out.append)
    assert [call.method for call in calls] == ["POST", "GET"]
    assert out[-1] == text.TEXT[lang]["request_failed"] + text.RECALL_HINT[lang]
    assert not session.previous
    assert not any(str(bad) == line for line in out if isinstance(bad, str) and bad)


@pytest.mark.parametrize("lang", text.LANGS)
@pytest.mark.parametrize("bad", BAD_STATES)
async def test_unknown_state_on_lookup_is_a_failed_result(lang, bad):
    """Lookup of an accepted batch reads once and sends nothing."""
    calls, out = [], []
    current = {"state": "running"}

    def send(request):
        calls.append(request)
        return receipt(request, state=current["state"])

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        session = queue.Session(lang=lang)
        await session.run(http, "질문", out.append, interval=0.001, timeout=0.02)
        assert BATCH in session.turns
        current["state"] = bad
        before = len(calls)
        await session.run(http, "/status " + BATCH, out.append)
    assert [call.method for call in calls[before:]] == ["GET"]
    assert out[-1] == text.TEXT[lang]["request_failed"] + text.RECALL_HINT[lang]


@pytest.mark.parametrize("lang", text.LANGS)
@pytest.mark.parametrize("state", ["queued", "claimed", "running"])
async def test_only_queue_states_are_progress(lang, state):
    calls, out = [], []

    def send(request):
        calls.append(request)
        return receipt(request, state=state)

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        session = queue.Session(lang=lang)
        await session.run(http, "질문", out.append, interval=0.001, timeout=0.02)
        await session.run(http, "/status " + BATCH, out.append)
    assert out[1] == text.TEXT[lang]["working"]
    assert out[-1] == text.TEXT[lang][state]
    assert [call.method for call in calls].count("POST") == 1


@pytest.mark.parametrize("lang", text.LANGS)
async def test_cancel_while_waiting_for_approval_sends_nothing(lang):
    calls = []

    def send(request):
        calls.append(request)
        return receipt(request)

    out = io.BytesIO()
    adapter, sid = new(out, lang)
    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        adapter.http = http
        adapter.receive(rpc("session/prompt", 3, sessionId=sid, prompt=[block("질문", lang)]))
        await asyncio.sleep(0)
        assert lines(out)[-1]["method"] == "session/request_permission"
        adapter.receive(rpc("session/cancel", sessionId=sid))
        await adapter.active[sid]
    emitted = out.getvalue().decode()
    assert not calls
    assert text.TEXT[lang]["stopped_before_send"] in emitted
    assert text.TEXT[lang]["no_consent"] not in emitted
    assert lines(out)[-1]["result"] == {"stopReason": "cancelled"}
    assert not adapter.sessions[sid].turns


@pytest.mark.parametrize("lang", text.LANGS)
async def test_cancel_during_lookup_never_posts(lang):
    calls, out = [], []
    first = {"done": False}

    async def send(request):
        calls.append(request)
        if first["done"] and request.method == "GET":
            await asyncio.sleep(0.05)
            return receipt(request, state="running")
        return receipt(request, state="running")

    async with client(19123, "fake", httpx.MockTransport(send)) as http:
        session = queue.Session(lang=lang)
        await session.run(http, "질문", out.append, interval=0.001, timeout=0.02)
        first["done"] = True
        before = len(calls)
        task = asyncio.create_task(session.run(http, "/status " + BATCH, out.append))
        await asyncio.sleep(0.01)
        session.stop.set()
        await task
    assert [call.method for call in calls[before:]] == ["GET"]
    assert out[-1] == text.TEXT[lang]["lookup_stopped"]


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["--config", "--lang", "en"], (None, "en", False)),
        (["--lang", "--config", "C:/x.toml"], (Path("C:/x.toml"), "ko", False)),
        (["--lang", "en", "--config"], (None, "en", False)),
        (["--lang"], (None, "ko", False)),
        (["--lang=", "--config", "C:/x.toml"], (None, "ko", False)),
        (["--lang", "fr"], (None, "ko", False)),
    ],
)
def test_missing_option_value_never_takes_the_next_option(argv, expected):
    assert acp.resolve(argv) == expected


def test_startup_message_names_no_language_values():
    for lang in text.LANGS:
        message = text.TEXT[lang]["startup_failed"]
        assert "fr" not in message.lower().split() and "--lang" not in message


@pytest.mark.parametrize(
    "argv,lang",
    [
        (["-h"], "ko"),
        (["--help"], "ko"),
        (["--lang", "en", "--help"], "en"),
        (["--lang=en", "-h"], "en"),
    ],
)
def test_help_exits_zero_with_fixed_text(argv, lang):
    """Help touches no config or network and never echoes other arguments."""
    root = Path(__file__).resolve().parents[1] / "src"
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), "--config", "relative-secret.toml", *argv],
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0 and proc.stderr == b""
    assert proc.stdout.decode("utf8").strip() == text.TEXT[lang]["help"]
    assert b"relative-secret" not in proc.stdout


def test_confirm_title_ko_is_plain():
    assert text.TEXT["ko"]["confirm_title"] == "닷에 보낼 내용입니다. 보낼까요?"
