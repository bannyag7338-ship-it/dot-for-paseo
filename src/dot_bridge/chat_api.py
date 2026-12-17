"""Narrow chat endpoints for the ACP adapter, on the loopback admin app only.

They accept only the chat key (never the admin key) and only the exact payload the
adapter builds. Reading or cancelling needs the per-turn key as ``X-Dot-Turn``; the
server stores and logs only an HMAC of it, and answers only for the batch that
HMAC was recorded with. Same OS account = trust boundary; the approval dialog
is client side and is not proven here.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import re
import secrets

from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from . import paseo_acp_text as text
from .config import Settings
from .engine import DotBridgeEngine
from .errors import BridgeError
from .pack import _strict_loads
from .paseo_acp_queue import check

TURN_KEY = re.compile(r"[0-9a-f]{32}")
BATCH_ID = re.compile(r"bat_[0-9a-f]{16}")
PAYLOAD_KEYS = {"request_id", "title", "channel", "persistent", "instructions", "tasks"}
TASK_KEYS = {"title", "prompt", "max_attempts"}
NAMESPACE = "dotchat1:"


def _invalid() -> BridgeError:
    return BridgeError("invalid_chat_batch", "Request does not match the chat format.", 422)


def validate(obj) -> tuple[str, dict]:
    """(turn key, exact kwargs for the queue); anything unexpected is refused."""
    if type(obj) is not dict or set(obj) != PAYLOAD_KEYS:
        raise _invalid()
    turn_key = obj["request_id"]
    lang = next((x for x in text.LANGS if obj["title"] == text.NAME[x]), None)
    tasks = obj["tasks"]
    if (
        type(turn_key) is not str
        or not TURN_KEY.fullmatch(turn_key)
        or lang is None
        or obj["channel"] != "default"
        or obj["persistent"] is not True
        or obj["instructions"] != text.RULES[lang]
        or type(tasks) is not list
        or len(tasks) != 1
        or type(tasks[0]) is not dict
        or set(tasks[0]) != TASK_KEYS
    ):
        raise _invalid()
    task = tasks[0]
    head = f"{text.RULES[lang]}\n{text.TEXT[lang]['question_header']}\n"
    prompt = task["prompt"]
    if (
        task["title"] != text.TASK_TITLE[lang]
        or type(task["max_attempts"]) is not int
        or task["max_attempts"] != 1
        or type(prompt) is not str
        or not prompt.startswith(head)
        or not prompt[len(head) :].strip()
    ):
        raise _invalid()
    try:
        check(prompt)
    except ValueError:
        raise _invalid() from None
    return turn_key, {
        "title": obj["title"],
        "channel": "default",
        "instructions": obj["instructions"],
        "persistent": True,
        "tasks": [{"title": task["title"], "prompt": prompt, "max_attempts": 1}],
    }


def chat_routes(settings: Settings, engine: DotBridgeEngine) -> list[Route]:
    chat_key = settings.chat_key
    assert chat_key is not None
    root = hmac.new(
        settings.storage_key.encode("ascii"), b"dot-bridge/chat-turn/v1", hashlib.sha256
    ).digest()

    def request_id(turn_key: str) -> str:
        return NAMESPACE + hmac.new(root, turn_key.encode("ascii"), hashlib.sha256).hexdigest()

    def authorize(request: Request) -> None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not secrets.compare_digest(
            token.encode("utf-8"), chat_key.encode("ascii")
        ):
            raise BridgeError("unauthorized", "Invalid or missing chat key.", 401)

    async def bound_batch(request: Request) -> str:
        """Batch id from the path, only if this turn's HMAC was recorded with it."""
        turn_key = request.headers.get("x-dot-turn", "")
        if not TURN_KEY.fullmatch(turn_key):
            raise BridgeError("invalid_turn", "Missing or malformed turn key.", 400)
        batch_id = request.path_params["batch_id"]
        recorded = await engine.store.batch_id_for_request(request_id(turn_key))
        if not BATCH_ID.fullmatch(batch_id) or recorded != batch_id:
            raise BridgeError("not_found", "Batch not found.", 404)
        return batch_id

    async def create(request: Request):
        authorize(request)
        if request.headers.get("content-type", "").split(";")[0].strip() != "application/json":
            raise BridgeError("invalid_content_type", "Expected application/json.", 415)
        try:
            payload = _strict_loads((await request.body()).decode("utf-8"), "chat")
        except (ValueError, UnicodeError, RecursionError):
            raise BridgeError("invalid_json", "Expected a valid JSON request body.", 400) from None
        turn_key, fields = validate(payload)
        batch = await engine.enqueue_batch(request_id=request_id(turn_key), metadata={}, **fields)
        # The stored copy carries the HMAC; the caller only ever sees its own key.
        return JSONResponse({**batch, "request_id": turn_key}, status_code=202)

    async def coding(request: Request):
        from .chat_coding import prepare

        authorize(request)
        if not settings.paseo_coding_roots:
            raise BridgeError('coding_disabled', 'Coding is not enabled.', 403)
        if request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
            raise _invalid()
        try:
            body = _strict_loads((await request.body()).decode('utf-8'), 'coding')
            if not isinstance(body, dict) or set(body) not in ({'command'}, {'command', 'digest', 'request_id'}):
                raise _invalid()
            fields, manifest, preview, digest = await asyncio.to_thread(prepare, settings, body['command'])
        except (ValueError, OSError, RecursionError):
            raise _invalid() from None
        if 'digest' not in body:
            return JSONResponse({'preview': preview, 'digest': digest})
        key = body['request_id']
        if not isinstance(key, str) or not TURN_KEY.fullmatch(key):
            raise _invalid()
        if body['digest'] != digest:
            raise BridgeError('preview_changed', 'Review the new preview before sending.', 409)
        batch = await engine.enqueue_batch(request_id=request_id(key), metadata={'coding': manifest}, **fields)
        return JSONResponse({**batch, 'request_id': key}, status_code=202)

    async def read(request: Request):
        authorize(request)
        batch = await engine.store.get_batch(await bound_batch(request))
        manifest = batch['metadata'].get('coding')
        agent = batch['metadata'].get('agent')
        if agent:
            from .chat_agent import agent_result

            task, = batch['tasks']
            if task['status'] == 'completed':
                try:
                    task['result'] = await asyncio.to_thread(agent_result, settings, batch['metadata'], manifest, task)
                except (ValueError, OSError, RecursionError, TypeError, KeyError):
                    task['result'] = None
        elif manifest:
            from .chat_coding import verified_summary

            task, = batch['tasks']
            if task['status'] == 'completed':
                try:
                    task['result'] = await asyncio.to_thread(verified_summary, settings, manifest, task)
                except (ValueError, OSError, RecursionError, TypeError, KeyError):
                    task['result'] = None
        return JSONResponse(batch)

    async def cancel(request: Request):
        authorize(request)
        res = await engine.store.cancel_batch(await bound_batch(request))
        if res.get("cancelled"):
            engine.wake_worker()
        return JSONResponse(res)

    async def agent_open(request: Request):
        from .chat_agent import open_session

        authorize(request)
        try:
            body = _strict_loads((await request.body()).decode('utf-8'), 'agent')
            found = await asyncio.to_thread(open_session, settings, body.get('cwd') if isinstance(body, dict) and set(body) == {'cwd'} else None)
        except (ValueError, OSError, RecursionError):
            found = None
        if found is None:
            raise BridgeError('not_found', 'Not found.', 404)
        return JSONResponse(found)

    def agent_round(prepare_name: str):
        async def handler(request: Request):
            from . import chat_agent

            authorize(request)
            if request.headers.get('content-type', '').split(';')[0].strip() != 'application/json':
                raise _invalid()
            try:
                body = _strict_loads((await request.body()).decode('utf-8'), 'agent')
                extra = ()
                retry = body.get('retry') if isinstance(body, dict) else None
                if retry is not None:
                    if (
                        not isinstance(retry, dict) or set(retry) != {'batch', 'key'}
                        or not isinstance(retry['batch'], str) or not BATCH_ID.fullmatch(retry['batch'])
                        or not isinstance(retry['key'], str) or not TURN_KEY.fullmatch(retry['key'])
                    ):
                        raise _invalid()
                    # Only the turn that owns the batch may reuse its result; the key is never put in the preview.
                    if await engine.store.batch_id_for_request(request_id(retry['key'])) != retry['batch']:
                        raise BridgeError('not_found', 'Batch not found.', 404)
                    prev = await engine.store.get_batch(retry['batch'])
                    extra = (await asyncio.to_thread(chat_agent.prior_attempt, settings, prev, body),)
                fields, meta, preview, digest = await asyncio.to_thread(getattr(chat_agent, prepare_name), settings, body, *extra)
            except chat_agent.Blocked as exc:
                raise BridgeError(exc.code, 'Repository state changed or has local changes.', 409) from None
            except (ValueError, OSError, RecursionError, TypeError, KeyError):
                raise _invalid() from None
            if 'digest' not in body:
                return JSONResponse({'preview': preview, 'digest': digest})
            key = body.get('request_id')
            if not isinstance(key, str) or not TURN_KEY.fullmatch(key):
                raise _invalid()
            if body['digest'] != digest:
                raise BridgeError('preview_changed', 'Review the new preview before sending.', 409)
            batch = await engine.enqueue_batch(request_id=request_id(key), metadata=meta, **fields)
            return JSONResponse({**batch, 'request_id': key}, status_code=202)

        return handler

    routes = [
        Route("/api/chat/batches", create, methods=["POST"]),
        Route("/api/chat/batches/{batch_id}", read, methods=["GET"]),
        Route("/api/chat/batches/{batch_id}/cancel", cancel, methods=["POST"]),
    ]
    if settings.paseo_coding_roots:
        routes.append(Route("/api/chat/batches/code", coding, methods=["POST"]))
    from .chat_agent import enabled

    if enabled(settings):
        routes += [
            Route("/api/chat/agent/open", agent_open, methods=["POST"]),
            Route("/api/chat/agent/step", agent_round("prepare_step"), methods=["POST"]),
            Route("/api/chat/agent/code", agent_round("prepare_code"), methods=["POST"]),
        ]
    return routes
