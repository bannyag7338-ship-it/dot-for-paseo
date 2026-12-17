"""ACP v1 over binary stdio, one event loop for all protocol writes."""

import asyncio
import json
import sys
import uuid
from pathlib import Path

from . import paseo_acp_agent as agent
from . import paseo_acp_text as text
from .config import Settings, read_acp_minimal
from .pack import _strict_loads, _unsafe_char
from .paseo_acp_queue import ERRORS, Session, client
from .paseo_acp_queue import message as build_message
from .paseo_acp_queue import reject_reason

PERMISSION_TIMEOUT = 120
MAX_LINE = 256 * 1024
MAX_ENVELOPE = 1024 * 1024  # only to correlate oversized requests
MODEL = "dot"


def options(lang):
    return [
        {
            "id": "model",
            "name": text.TEXT[lang]["model"],
            "category": "model",
            "type": "select",
            "currentValue": MODEL,
            "options": [{"value": MODEL, "name": text.NAME[lang]}],
        }
    ]


def extract(blocks, lang="ko"):
    if not isinstance(blocks, list) or len(blocks) != 1:
        raise ValueError
    block = blocks[0]
    if (
        not isinstance(block, dict)
        or set(block) != {"type", "text"}
        or block.get("type") != "text"
        or not isinstance(block.get("text"), str)
    ):
        raise ValueError
    body = block["text"].replace("\r\n", "\n")
    if "\n" not in body:
        # One line is plain text. Only this mode's own markers are refused, so a
        # stray [dot] stays ordinary text in Korean mode.
        if any(marker in body for pair in text.BOUNDARIES[lang] for marker in pair):
            raise ValueError
        return body
    # Several lines need exactly one wrapped pair of this mode. Mixed, nested
    # or unpaired markers of any mode are rejected here, never half-parsed.
    for opening, closing in text.BOUNDARIES[lang]:
        if body.startswith(opening + "\n") and body.endswith("\n" + closing):
            inner = body[len(opening) + 1 : -(len(closing) + 1)]
            if any(marker in inner for marker in text.ALL_MARKERS):
                raise ValueError
            return inner
    raise ValueError


class Adapter:
    def __init__(self, http, writer, lang="ko", confirm=True):
        if lang not in text.LANGS:
            raise ValueError
        self.lang = lang
        # True: ask before every send (three buttons). False: send right away after the usual checks.
        self.ask = confirm
        self.http = http
        self.writer = writer
        self.ready = False
        self.sessions: dict[str, Session] = {}
        self.active: dict[str, asyncio.Task] = {}
        self.ids = set()
        self.permissions: dict[str, tuple[str, asyncio.Future]] = {}
        # The one option id that counts as yes for each open request.
        self.expect: dict[str, str] = {}

    def write(self, **fields):
        line = json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False, separators=(",", ":"))
        self.writer.write(line.encode("utf8") + b"\n")
        self.writer.flush()

    def error(self, rid, code, message):
        self.write(id=rid, error={"code": code, "message": message})

    def stop(self, sid):
        self.sessions[sid].stop.set()
        for owner, future in self.permissions.values():
            if owner == sid and not future.done():
                future.set_result(False)

    async def confirm(self, sid, preview, lang):
        # Paseo 0.21.4 excludes chooser requests (two allow_once options) from
        # auto-accept. A generic allow selects the FIRST option: never dispatch.
        return await self.ask_user(
            sid, preview, lang, "confirm_title", "send",
            (("local", "choice_local"), ("send", "choice_send")),
        )

    async def confirm_apply(self, sid, preview, lang):
        # A different title and option ids than a send, so the yes for a send
        # (or an auto-accept of the first option) can never apply a change.
        return await self.ask_user(
            sid, preview, lang, "agent_apply_title", "apply",
            (("hold", "choice_hold"), ("apply", "choice_apply")),
        )

    async def ask_user(self, sid, preview, lang, title, yes, choices):
        key = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self.permissions[key] = (sid, future)
        self.expect[key] = yes
        try:
            self.write(
                id=key,
                method="session/request_permission",
                params={
                    "sessionId": sid,
                    "toolCall": {
                        "toolCallId": key,
                        "title": text.TEXT[lang][title],
                        "kind": "other",
                        "content": [
                            {"type": "content", "content": {"type": "text", "text": preview}}
                        ],
                    },
                    "options": [
                        *(
                            {"optionId": option, "kind": "allow_once", "name": text.TEXT[lang][name]}
                            for option, name in choices
                        ),
                        {
                            "optionId": "deny",
                            "kind": "reject_once",
                            "name": text.TEXT[lang]["choice_deny"],
                        },
                    ],
                },
            )
            return await asyncio.wait_for(future, PERMISSION_TIMEOUT)
        except TimeoutError:
            return False
        finally:
            self.permissions.pop(key, None)
            self.expect.pop(key, None)

    async def prompt(self, rid, sid, blocks):
        session = self.sessions[sid]
        lang = session.lang

        def emit(message):
            update = {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": message + "\n"},
            }
            self.write(method="session/update", params={"sessionId": sid, "update": update})

        question = None
        try:
            try:
                question = extract(blocks, lang)
                # Plain-text alternatives for clients that intercept slash commands.
                head, space, rest = question.strip().partition(" ")
                if head in ("코딩:", "code:"):
                    question = "/code" + space + rest
                plain = session.cwd is not None and head in ("채팅:", "chat:")  # the user asked for a plain chat turn
                if plain:
                    question = rest.strip()
                lookup, _ = text.lookup(question)
                if session.stop.is_set():
                    emit(text.TEXT[lang]["stopped_before_send"])
                elif question.strip().split(maxsplit=1)[:1] == ["/code"]:
                    await session.code(self.http, question.strip(), emit,
                                       lambda preview: self.confirm(sid, preview, lang))
                elif not lookup and not plain and await self.direct(sid, session, question, emit):
                    pass
                elif not lookup and self.ask and not await self.confirm(
                    sid, build_message(question, session.previous, lang=lang), lang
                ):
                    emit(
                        text.TEXT[lang]["stopped_before_send"]
                        if session.stop.is_set()
                        else text.TEXT[lang]["no_consent"]
                    )
                else:
                    await session.run(self.http, question, emit)
            except ERRORS:
                # A shape problem (several blocks, attachments, markers) has no question yet.
                emit(text.TEXT[lang][reject_reason(question) if question is not None else "reject"])
            except Exception:  # noqa: BLE001 - never leave the request hanging, never show details
                emit(text.TEXT[lang]["internal_error"])
            self.write(
                id=rid, result={"stopReason": "cancelled" if session.stop.is_set() else "end_turn"}
            )
        finally:
            self.active.pop(sid)
            self.ids.remove(rid)

    async def direct(self, sid, session, question, emit):
        """Direct work mode for a bound project. False: use the ordinary chat path."""
        lang = session.lang
        return await agent.route(
            session,
            self.http,
            question,
            emit,
            lambda preview: self.confirm(sid, preview, lang),
            lambda preview: self.confirm_apply(sid, preview, lang),
        )

    def receive(self, line):
        lang = self.lang
        try:
            obj = _strict_loads(line.decode("utf8"), "rpc")
        except ValueError:
            self.error(None, -32700, text.TEXT[lang]["invalid_json"])
            return
        if isinstance(obj, dict) and "method" not in obj and "id" in obj:
            key = obj["id"]
            pending = self.permissions.get(key) if isinstance(key, str) else None
            if pending and not pending[1].done():
                pending[1].set_result(
                    obj.get("jsonrpc") == "2.0"
                    and "error" not in obj
                    and obj.get("result")
                    == {"outcome": {"outcome": "selected", "optionId": self.expect.get(key)}}
                )
            return
        if (
            not isinstance(obj, dict)
            or obj.get("jsonrpc") != "2.0"
            or not isinstance(obj.get("method"), str)
        ):
            self.error(None, -32600, text.TEXT[lang]["invalid_request"])
            return
        method = obj["method"]
        params = obj.get("params", {})
        sid = params.get("sessionId") if isinstance(params, dict) else None
        session = self.sessions.get(sid) if isinstance(sid, str) else None
        if "id" not in obj:
            if method == "session/cancel" and session and sid in self.active:
                self.stop(sid)
            return
        rid = obj["id"]
        if (
            type(rid) not in (str, int)
            or (isinstance(rid, str) and (len(rid) > 128 or not rid.isprintable()))
            or rid in self.ids
        ):
            self.error(None, -32600, text.TEXT[lang]["invalid_rid"])
            return
        if not isinstance(params, dict):
            self.error(rid, -32602, text.TEXT[lang]["invalid_params"])
            return
        if method == "initialize" and not self.ready:
            self.ready = True
            result = {
                "protocolVersion": 1,
                "agentInfo": {"name": "dot-bridge", "title": text.NAME[lang], "version": "0.1.0"},
                "agentCapabilities": {},
                "authMethods": [],
            }
        elif not self.ready:
            self.error(rid, -32002, text.TEXT[lang]["init_first"])
            return
        elif method == "session/new":
            sid = uuid.uuid4().hex
            cwd = params.get("cwd")
            if not (
                isinstance(cwd, str)
                and 0 < len(cwd) <= 1024
                and Path(cwd).is_absolute()
                and not any(_unsafe_char(c) for c in cwd)
            ):
                cwd = None
            self.sessions[sid] = Session(lang=lang, cwd=cwd)
            result = {
                "sessionId": sid,
                "models": {
                    "currentModelId": MODEL,
                    "availableModels": [{"modelId": MODEL, "name": text.NAME[lang]}],
                },
                "configOptions": options(lang),
            }
        elif method not in (
            "session/set_model",
            "session/set_config_option",
            "session/prompt",
            "session/cancel",
        ):
            self.error(rid, -32601, text.TEXT[lang]["method_unsupported"])
            return
        elif not session:
            self.error(rid, -32602, text.TEXT[lang]["no_session"])
            return
        elif method == "session/cancel":
            if sid in self.active:
                self.stop(sid)
            result = {}
        elif method == "session/prompt":
            if sid in self.active:
                self.error(rid, -32000, text.TEXT[lang]["in_progress"])
                return
            message_id = params.get("messageId")
            if message_id is not None:
                if not isinstance(message_id, str) or not 1 <= len(message_id) <= 256:
                    self.error(rid, -32602, text.TEXT[lang]["invalid_message_id"])
                    return
                if message_id in session.messages:
                    self.error(rid, -32000, text.TEXT[lang]["duplicate_message"])
                    return
                session.messages.add(message_id)
            session.stop.clear()
            self.ids.add(rid)
            self.active[sid] = asyncio.create_task(self.prompt(rid, sid, params.get("prompt")))
            return
        elif method == "session/set_model" and params.get("modelId") == MODEL:
            result = {}
        elif (
            method == "session/set_config_option"
            and params.get("configId") == "model"
            and params.get("value") == MODEL
        ):
            result = {"configOptions": options(lang)}
        else:
            self.error(rid, -32602, text.TEXT[lang]["bad_model"])
            return
        self.write(id=rid, result=result)

    async def serve(self, reader):
        try:
            while line := await asyncio.to_thread(reader.readline, MAX_ENVELOPE + 1):
                if len(line) > MAX_ENVELOPE or not line.endswith(b"\n"):
                    # Hard framing limit: never parse a partial message.
                    break
                if len(line) > MAX_LINE:
                    try:
                        obj = _strict_loads(line.decode("utf8"), "rpc")
                    except ValueError:
                        break
                    if not isinstance(obj, dict) or "method" not in obj:
                        break
                    rid = obj.get("id")
                    if type(rid) is int or (
                        isinstance(rid, str) and len(rid) <= 128 and rid.isprintable()
                    ):
                        self.error(rid, -32600, text.TEXT[self.lang]["too_large"])
                    continue
                self.receive(line)
        finally:
            for sid in self.active:
                self.stop(sid)
            await asyncio.gather(*self.active.values(), return_exceptions=True)


def resolve_full(argv):
    """(config path or None, language, parsed cleanly, chat-only flag, confirm flag).

    No argparse: every error path must stay free of the caller's raw values
    (paths, unknown options, invalid language). Unique prefixes of check are
    accepted like argparse, ``--lang=en`` and ``--lang en`` are both read,
    and the last valid language wins so one language is used everywhere.
    ``--chat-only`` and ``--confirm`` are flags without a value. ``--chat-only``
    needs at least ``--ch`` so the old short form ``--c`` keeps meaning
    ``--config``. ``--confirm`` needs at least ``--confir`` so the older short
    forms ``--co``, ``--con``, ``--conf`` and ``--confi`` keep meaning ``--config``.
    """
    config, lang, ok, index, chat_only, confirm = None, "ko", True, 0, False, False
    while index < len(argv):
        item = argv[index]
        name, eq, value = item.partition("=")
        if not item.startswith("--") or len(name) < 3:
            ok = False
            break
        matches = [
            option for option in ("config", "lang", "chat-only") if ("--" + option).startswith(name)
        ]
        if len(name) >= len("--confir") and "--confirm".startswith(name):
            matches.append("confirm")
        if name == "--c":
            matches = ["config"]
        if len(matches) != 1:
            ok = False
            break
        key = matches[0]
        if key in ("chat-only", "confirm"):
            if eq:
                ok = False
                break
            if key == "chat-only":
                chat_only = True
            else:
                confirm = True
            index += 1
            continue
        if eq:
            if not value:
                ok = False
                break
        elif index + 1 < len(argv) and not argv[index + 1].startswith("--"):
            index += 1
            value = argv[index]
        else:
            # A missing value never swallows the next option; keep scanning so
            # a valid language elsewhere still decides the message language.
            ok = False
            index += 1
            continue
        if key == "lang":
            if value not in text.LANGS:
                ok = False
                break
            lang = value
        else:
            config = Path(value)
        index += 1
    return config, lang, ok, chat_only, confirm


def resolve_all(argv):
    """(config path or None, language, parsed cleanly, chat-only flag): the earlier contract."""
    return resolve_full(argv)[:4]


def resolve(argv):
    """(config path or None, language, parsed cleanly): the original contract."""
    return resolve_all(argv)[:3]


async def main():
    path, lang, ok, chat_only, confirm = resolve_full(sys.argv[1:])
    if not ok or path is None or not path.is_absolute():
        raise ValueError
    # The three-key chat file is read strictly; anything else is a full config.
    # A configured chat key is the only key used: no fallback to the admin key.
    # With --chat-only the three-key file is the only accepted shape: a missing,
    # unreadable or fuller file stops here and never reaches the admin key.
    minimal = read_acp_minimal(path)
    if chat_only and not minimal:
        raise ValueError
    if minimal:
        host, port, key = minimal
        chat = True
    else:
        settings = Settings.from_file(path)
        host = settings.host
        if host != "127.0.0.1":
            raise ValueError
        port, chat = settings.admin_port, settings.chat_key is not None
        key = settings.chat_key if chat else settings.api_key
    if host != "127.0.0.1":
        raise ValueError
    async with client(port, key, chat=chat) as http:
        await Adapter(http, sys.stdout.buffer, lang, confirm).serve(sys.stdin.buffer)


if __name__ == "__main__":
    # Resolve once: the language that was accepted before a later failure is
    # kept, so the fixed message matches the session the user asked for.
    _, startup_lang, _ = resolve(sys.argv[1:])
    if any(arg in ("-h", "--help") for arg in sys.argv[1:]):
        # Fixed help only: no config, no network, no echo of the other arguments.
        # The language ignores the help flags, so their position never matters.
        _, help_lang, _ = resolve([arg for arg in sys.argv[1:] if arg not in ("-h", "--help")])
        sys.stdout.buffer.write(text.TEXT[help_lang]["help"].encode("utf8") + b"\n")
        sys.stdout.buffer.flush()
        sys.exit(0)
    try:
        asyncio.run(main())
    except (*ERRORS, OSError, KeyboardInterrupt):
        # Write raw UTF-8: a cp949 console would raise on these strings and
        # leave a mojibake traceback instead of the fixed message.
        message = text.TEXT[startup_lang]["startup_failed"]
        sys.stderr.buffer.write(message.encode("utf8") + b"\n")
        sys.stderr.buffer.flush()
        sys.exit(1)
