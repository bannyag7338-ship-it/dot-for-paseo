"""Process-local Dot turns. No filesystem context or queue discovery."""

import asyncio
import hashlib
import json
import re
import uuid
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field

import httpx

from . import paseo_acp_text as text
from .pack import (
    _WEB_PATH_RE,
    _check_no_local_path,
    _check_text_safe,
    _strict_loads,
    _unsafe_char,
)
from .paseo_acp_text import KO, TASK_TITLE
from .sandbox import _SECRET_FIELD

ERRORS = (
    httpx.HTTPError,
    TimeoutError,
    ValueError,
    TypeError,
    KeyError,
    AttributeError,
    RecursionError,
)
REQUEST_SECONDS = 2.5  # in-flight call + cancel + recheck fit the 10 s interrupt grace
LIMIT = 512 * 1024
LOCAL = re.compile(
    r"\\\\|(?<![\w.])/\S|(?:^|[\s=:\"'])\\\S|/(?:tmp|etc|var|root|mnt|opt|usr)/", re.IGNORECASE
)
SECRET = re.compile(
    rf"(?i)(?:\b|(?<=_))(?:{_SECRET_FIELD}|token|secret|authorization)[\"']?\s*[:=]"
    r"|\bbearer\s+\S+|\b\d{6}-[1-8]\d{6}\b|\b[a-z][a-z0-9+.\-]{0,31}://[^/\s?#]*@"
    r"|(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{1,64}@"
    r"[A-Za-z0-9-]{1,63}(?:[.][A-Za-z0-9-]{1,63}){1,12}(?![A-Za-z0-9-])"
)


def check(text: str, *, limit=32000) -> None:
    if not isinstance(text, str) or not text.strip() or len(text) > limit:
        raise ValueError
    if any(_unsafe_char(c) and c != "\n" for c in text):
        raise ValueError
    _check_text_safe(text, "chat")
    _check_no_local_path(text, "chat")
    if LOCAL.search(_WEB_PATH_RE.sub(" ", text)) or SECRET.search(text):
        raise ValueError


def reject_reason(question) -> str:
    """The text key of the one plain reason a question is not sent. Never carries the matched text."""
    if not isinstance(question, str) or not question.strip():
        return "reject_other"
    if len(question) > 32000:
        return "reject_length"
    if any(_unsafe_char(c) and c != "\n" for c in question):
        return "reject_format"
    try:
        _check_text_safe(question, "chat")
    except Exception:  # noqa: BLE001 - only the category is used
        return "reject_secret"
    try:
        _check_no_local_path(question, "chat")
    except Exception:  # noqa: BLE001
        return "reject_path"
    if SECRET.search(question):
        return "reject_secret"
    if LOCAL.search(_WEB_PATH_RE.sub(" ", question)):
        return "reject_path"
    return "reject_other"


def message(question: str, previous: tuple[str, str] | None, *, lang: str = KO) -> str:
    """Build the exact text previewed for approval and sent to Dot (one function)."""
    check(question)
    prompt = f"{text.RULES[lang]}\n{label(lang, 'question_header')}\n{question}"
    if previous:
        old_question, answer = previous
        check(old_question)
        check(answer)
        context = label(lang, "previous", question=old_question, answer=answer)
        prompt += context if len(prompt + context) <= 32000 else label(lang, "omitted")
    check(prompt)
    return prompt


def label(lang: str, key: str, **values) -> str:
    if lang not in text.LANGS:
        raise ValueError
    word = text.TEXT[lang][key]
    return word.format_map(values) if values else word


def render(task: dict, *, lang: str = KO) -> tuple[str, str]:
    """(answer, text shown in chat). The chat shows the answer; sources and unverified items only if present."""
    answer = task["result"]["answer"]
    check(answer)
    shown = [answer]
    for key, title in (("sources", "sources_title"), ("unverified", "unverified_title")):
        values = task[key]
        if not isinstance(values, list):
            raise TypeError
        for item in values:
            check(item)
        if values:
            shown.append(label(lang, title) + "\n" + "\n".join("- " + item for item in values))
    body = "\n".join(shown)
    check(body, limit=64000)
    # Plain text, but nothing in it can turn into a link, an image, an HTML tag or a code fence.
    return answer, literal_text(body)


def literal_text(body):
    literal = body.replace("`", "｀").replace("://", "：//").replace("@", "＠")
    literal = literal.replace("](", "］(").replace("<", "＜").replace(">", "＞")
    literal = re.sub(r"(?i)\bwww\.", "www。", literal)
    return literal


class _Client(httpx.AsyncClient):
    prefix = "/api/batches"  # chat mode: /api/chat/batches plus the per-turn header


def client(port: int, key: str, transport=None, *, chat: bool = False) -> httpx.AsyncClient:
    http = _Client(
        base_url=f"http://127.0.0.1:{int(port)}",
        headers={"Authorization": f"Bearer {key}", "Accept-Encoding": "identity"},
        follow_redirects=False,
        trust_env=False,
        transport=transport,
        timeout=8,
    )
    if chat:
        http.prefix = "/api/chat/batches"
    return http


async def request(http: httpx.AsyncClient, path="", body=None, turn=None, prefix=None) -> dict:
    method = "GET" if body is None else "POST"
    prefix = prefix or getattr(http, "prefix", "/api/batches")
    headers = {"X-Dot-Turn": turn} if turn and prefix != "/api/batches" else None
    async with (
        asyncio.timeout(REQUEST_SECONDS),
        http.stream(method, prefix + path, json=body, headers=headers) as resp,
    ):
        resp.raise_for_status()
        if resp.headers.get("content-encoding", "identity") != "identity":
            raise ValueError
        data = bytearray()
        async for chunk in resp.aiter_bytes():
            if len(data) + len(chunk) > LIMIT:
                raise ValueError
            data.extend(chunk)
        obj = _strict_loads(data.decode("utf-8"), "admin")
        if not isinstance(obj, dict):
            raise TypeError
        return obj


@dataclass
class Turn:
    question: str
    key: str = field(default_factory=lambda: uuid.uuid4().hex)
    batch: str = ""
    task: str = ""
    coding: bool = False
    kind: str = ""  # direct work rounds: "explore" or "code"

    async def read(self, http):
        data = await request(http, "/" + self.batch, turn=self.key)
        (task,) = data["tasks"]
        if (
            data["batch_id"] != self.batch
            or task["task_id"] != self.task
            or task["batch_id"] != self.batch
        ):
            raise ValueError
        # Only a known queue state is a result; anything else (wrong type,
        # no_consent, ...) fails closed instead of becoming wording.
        if type(task["status"]) is not str or task["status"] not in text.STATES:
            raise ValueError
        return task

    async def cancel(self, http, lang: str = KO):
        if not self.batch:
            return label(lang, "uncertain")
        # Always re-read, even if the cancellation response was lost.
        with suppress(*ERRORS):
            await request(http, f"/{self.batch}/cancel", {}, turn=self.key)
        try:
            status = (await self.read(http))["status"]
            return label(
                lang,
                {
                    "completed": "completed_recall",
                    "cancelled": "cancel_confirmed",
                    "failed": "already_failed",
                }.get(status, "cancel_uncertain"),
            )
        except ERRORS:
            return label(lang, "cancel_uncertain")


@dataclass
class Session:
    previous: tuple[str, str] | None = None
    turns: dict[str, Turn] = field(default_factory=dict)
    messages: set[str] = field(default_factory=set)
    stop: asyncio.Event = field(default_factory=asyncio.Event)
    lang: str = KO
    cwd: str | None = None  # from session/new, only for the local direct work mode
    recent: tuple | None = None  # (project, file names) of the last applied change in this chat
    agent: bool | None = None  # False once the bridge said this folder has no direct work mode

    async def code(self, http, command, emit, confirm, *, interval=4):
        lang = self.lang
        if ' -- ' not in command:
            emit(label(lang, 'code_usage'))
            return
        if getattr(http, 'prefix', None) != '/api/chat/batches':
            emit(label(lang, 'code_setup'))
            return
        try:
            proposal = await request(http, '/code', {'command': command})
            preview = proposal['preview']
            digest = hashlib.sha256(preview.encode('utf-8')).hexdigest()
            if digest != proposal['digest']:
                raise ValueError
        except ERRORS:
            emit(label(lang, 'code_setup'))
            return
        if self.stop.is_set() or not await confirm(preview) or self.stop.is_set():
            emit(label(lang, 'no_consent'))
            return
        await self.run(http, command, emit, interval=interval, approval=digest)

    async def run(
        self, http, question: str, emit: Callable[[str], None], *, timeout=1800, interval=4, approval=None
    ):
        lang = self.lang
        lookup, batch = text.lookup(question.strip())
        recall = lookup and approval is None
        if recall:
            turn = self.turns.get(batch) if batch else None
            if not turn:
                emit(label(lang, "lookup_id_missing" if not batch else "lookup_missing"))
                return
        elif approval is not None:
            turn = Turn(question, coding=True)
            payload = {'request_id': turn.key, 'command': question, 'digest': approval}
        else:
            turn = Turn(question)
            prompt = message(question, self.previous, lang=lang)
            payload = {
                "request_id": turn.key,
                "title": text.NAME[lang],
                "channel": "default",
                "persistent": True,
                "instructions": text.RULES[lang],
                "tasks": [{"title": TASK_TITLE[lang], "prompt": prompt, "max_attempts": 1}],
            }
        if self.stop.is_set():
            emit(label(lang, "lookup_stopped" if recall else "stopped_before_send"))
            return
        try:
            if not recall:
                for attempt in range(2):
                    if self.stop.is_set():
                        break
                    try:
                        receipt = await request(http, "/code" if turn.coding else "", body=payload)
                    except (httpx.TransportError, TimeoutError):
                        # Same request_id and body: at most one extra try per turn.
                        if attempt:
                            raise
                        continue
                    batch = receipt["batch_id"]
                    (task,) = receipt["tasks"]
                    if (
                        receipt["request_id"] != turn.key
                        or not re.fullmatch("bat_[0-9a-f]{16}", batch)
                        or task["batch_id"] != batch
                        or not re.fullmatch("tsk_[0-9a-f]{16}", task["task_id"])
                    ):
                        raise ValueError
                    turn.batch, turn.task = batch, task["task_id"]
                    self.turns[batch] = turn
                    emit(label(lang, "accepted", batch=batch))
                    break
            last = None
            async with asyncio.timeout(timeout):
                while not self.stop.is_set():
                    task = await turn.read(http)
                    if self.stop.is_set():
                        break
                    state = task["status"]
                    if state == "completed":
                        if turn.kind:
                            emit(label(lang, "agent_recalled"))
                            return
                        if turn.coding:
                            report = task['result']
                            if not report:
                                emit(label(lang, 'code_invalid'))
                                return
                            diff = '\n'.join(report['diff']) or label(lang, 'code_unchanged')
                            details = {k: report[k] for k in ('tests', 'notes', 'test_sources')}
                            shown = json.dumps(details, ensure_ascii=False, indent=2)
                            emit(label(lang, 'code_result') + '\n' + report['base'] + '\n' + literal_text(diff + '\n' + shown))
                            return
                        answer, done = render(task, lang=lang)
                        emit(done)
                        if not recall:
                            self.previous = turn.question, answer
                        return
                    if state in ("failed", "cancelled"):
                        emit(label(lang, "failed" if state == "failed" else "queue_cancelled"))
                        return
                    if recall:
                        progress = task.get("latest_progress")
                        emit(label(lang, state) + (label(lang, "progress") if progress else ""))
                    elif last is None:
                        emit(label(lang, "working"))  # once per turn, whatever the queue state
                        last = state
                    if recall:
                        return
                    try:
                        await asyncio.wait_for(self.stop.wait(), interval)
                    except TimeoutError:
                        pass
        except ERRORS as exc:
            if not self.stop.is_set():
                if turn.coding and isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 409:
                    emit(label(lang, 'code_changed'))
                    return
                timed = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                reason = label(lang, "timeout" if timed else "request_failed")
                if isinstance(exc, httpx.HTTPStatusError):
                    reason += f" (HTTP {exc.response.status_code})"
                emit(reason + label(lang, "recall_hint" if turn.batch else "uncertain_hint"))
                return
        emit(
            label(lang, "lookup_stopped")
            if recall
            else label(lang, "stop_prefix") + await turn.cancel(http, lang)
        )
