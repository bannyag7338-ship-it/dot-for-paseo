"""Direct work mode, ACP side: one plain request, Dot picks the files, nothing runs here.

Every round that sends something needs its own consent (file names or file
contents leave the PC). The folder is only touched by ``agent_apply`` after a
separate apply choice. The path of the folder is never sent to Dot.
"""

import asyncio
import hashlib
from pathlib import Path

import httpx

from . import agent_apply, agent_git
from .paseo_acp_queue import ERRORS, Turn, check, label, literal_text, reject_reason, request

PREFIX = "/api/chat/agent"
MAX_STEPS = 4
MAX_REQUEST = 4000
MAX_RETRIES = 2  # extra coding rounds after a reported test failure


def _reason(lang, exc, turn):
    code = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
    if code == 409:
        return label(lang, "agent_changed")
    if code == 422 and not turn.batch:
        return label(lang, "agent_invalid")
    timed = isinstance(exc, (TimeoutError, httpx.TimeoutException))
    reason = label(lang, "timeout" if timed else "request_failed")
    if code is not None:
        reason += f" (HTTP {code})"
    return reason + label(lang, "recall_hint" if turn.batch else "uncertain_hint")


async def _poll(session, http, turn, emit, interval, timeout):
    lang, shown = session.lang, False
    async with asyncio.timeout(timeout):
        while not session.stop.is_set():
            task = await turn.read(http)
            if session.stop.is_set():
                return None
            state = task["status"]
            if state == "completed":
                return task
            if state in ("failed", "cancelled"):
                emit(label(lang, "failed" if state == "failed" else "queue_cancelled"))
                return None
            if not shown:
                emit(label(lang, "working"))
                shown = True
            try:
                await asyncio.wait_for(session.stop.wait(), interval)
            except TimeoutError:
                pass
    return None


async def _exchange(session, http, path, fields, kind, emit, confirm, interval, timeout=1800):
    """Preview, consent, send one round, wait for it. The finished task, or None with the reason already shown."""
    lang = session.lang
    turn = Turn(fields["request"], kind=kind)
    try:
        proposal = await request(http, path, fields, prefix=PREFIX)
        preview = proposal["preview"]
        digest = hashlib.sha256(preview.encode("utf-8")).hexdigest()
        if not isinstance(preview, str) or digest != proposal["digest"]:
            raise ValueError
        if session.stop.is_set() or not await confirm(preview) or session.stop.is_set():
            emit(label(lang, "no_consent"))
            return None
        body = {**fields, "digest": digest, "request_id": turn.key}
        for attempt in range(2):
            if session.stop.is_set():
                break
            try:
                receipt = await request(http, path, body, prefix=PREFIX)
            except (httpx.TransportError, TimeoutError):
                if attempt:
                    raise
                continue
            batch = receipt["batch_id"]
            (task,) = receipt["tasks"]
            if (
                receipt["request_id"] != turn.key
                or not isinstance(batch, str)
                or task["batch_id"] != batch
                or not isinstance(task["task_id"], str)
            ):
                raise ValueError
            turn.batch, turn.task = batch, task["task_id"]
            session.turns[batch] = turn
            emit(label(lang, "accepted", batch=batch))
            break
        if not turn.batch:
            emit(label(lang, "stopped_before_send"))
            return None
        done = await _poll(session, http, turn, emit, interval, timeout)
        if done is not None or not session.stop.is_set():
            return done
    except ERRORS as exc:
        if not session.stop.is_set():
            emit(_reason(lang, exc, turn))
            return None
    emit(label(lang, "stop_prefix") + await turn.cancel(http, lang))
    return None


def _tests_text(lang, tests):
    final = tests.get("final") if isinstance(tests, dict) else None
    shown = [label(lang, "agent_tests", final=label(lang, "agent_final_" + (final if final in ("passed", "failed", "not_run") else "unknown")))]
    for item in tests.get("attempts", []) if isinstance(tests, dict) else []:
        code = item.get("exit_code")
        shown.append(
            label(lang, "agent_attempt", command=item.get("command", ""), code="?" if code is None else code, result=item.get("result", ""))
        )
    return "\n".join(shown)


async def route(session, http, question, emit, confirm, confirm_apply, *, interval=4) -> bool:
    """True when this request was handled here. False means: use the ordinary chat path."""
    if session.cwd is None or session.agent is False or getattr(http, "prefix", None) != "/api/chat/batches":
        return False
    lang = session.lang
    try:
        info = await request(http, "/open", {"cwd": session.cwd}, prefix=PREFIX)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 404):
            session.agent = False
            return False
        emit(label(lang, "agent_unavailable"))
        return True
    except ERRORS:
        emit(label(lang, "agent_unavailable"))
        return True
    try:
        alias, head, dirty, filtered = info["alias"], info["head"], info["dirty"], info.get("filtered", False)
        if not isinstance(alias, str) or not isinstance(head, str) or not agent_git.SHA.fullmatch(head) or type(dirty) is not bool or type(filtered) is not bool:
            raise ValueError
        top = await asyncio.to_thread(agent_git.toplevel, Path(session.cwd))
        if await asyncio.to_thread(agent_git.head, top) != head:
            emit(label(lang, "agent_head"))
            return True
    except (*ERRORS, OSError):
        emit(label(lang, "agent_unavailable"))
        return True
    if filtered:
        emit(label(lang, "agent_filter"))
        return True
    if dirty:
        emit(label(lang, "agent_dirty"))
        return True
    try:
        if len(question) > MAX_REQUEST:
            raise ValueError
        check(question, limit=MAX_REQUEST)
    except ERRORS:
        emit(label(lang, reject_reason(question) if len(question) <= MAX_REQUEST else "reject_length"))
        return True
    pinned = {"alias": alias, "head": head, "request": question, "lang": lang}
    steps = []
    recent = list(session.recent[1]) if session.recent and session.recent[0] == alias else []
    for _ in range(MAX_STEPS):
        task = await _exchange(session, http, "/step", {**pinned, "steps": steps, **({"recent": recent} if recent else {})}, "explore", emit, confirm, interval)
        if task is None:
            return True
        found = task.get("result")
        if not isinstance(found, dict) or len(found) != 1 and set(found) != {"modify", "readonly"}:
            emit(label(lang, "agent_bad_result"))
            return True
        if "answer" in found and isinstance(found["answer"], str):
            emit(literal_text(found["answer"]))
            session.previous = question, found["answer"]
            return True
        if set(found) in ({"read"}, {"search"}):
            steps.append(found)
            continue
        if set(found) == {"modify", "readonly"} and isinstance(found["modify"], list) and isinstance(found["readonly"], list):
            break
        emit(label(lang, "agent_bad_result"))
        return True
    else:
        emit(label(lang, "agent_budget"))
        return True
    return await _code(session, http, top, pinned, found, question, emit, confirm, confirm_apply, interval)


async def _code(session, http, top, pinned, found, question, emit, confirm, confirm_apply, interval):
    lang = session.lang
    fields = {**pinned, "modify": found["modify"], "readonly": found["readonly"]}
    for attempt in range(MAX_RETRIES + 1):
        task = await _exchange(session, http, "/code", fields, "code", emit, confirm, interval)
        if task is None:
            return True
        report = task.get("result")
        if not isinstance(report, dict) or not isinstance(report.get("files"), dict):
            emit(label(lang, "code_invalid"))
            return True
        if not report["files"]:
            emit(label(lang, "code_unchanged"))
            return True
        if not set(report["files"]) <= set(found["modify"]) or not isinstance(report.get("diff"), list):
            emit(label(lang, "code_invalid"))
            return True
        tests = report.get("tests")
        notes = report.get("notes")
        shown = [label(lang, "agent_result"), literal_text("\n".join(str(x) for x in report["diff"])), literal_text(_tests_text(lang, tests))]
        if isinstance(notes, str) and notes:
            shown.append(literal_text(label(lang, "agent_notes") + notes))
        emit("\n".join(shown))
        final = tests.get("final") if isinstance(tests, dict) else None
        if final == "failed" and tests.get("executed") is True and attempt < MAX_RETRIES and task.get("batch_id") in session.turns:
            # The bridge feeds Dot its own previous diff and failure report; the next round needs its own consent.
            emit(label(lang, "agent_retry", n=attempt + 1))
            fields = {**fields, "retry": {"batch": task["batch_id"], "key": session.turns[task["batch_id"]].key}}
            continue
        break
    if not (isinstance(tests, dict) and final == "passed" and tests.get("executed") is True):
        emit(label(lang, "agent_no_apply_tests"))
        return True
    try:
        # Only now, right before asking to apply: this PC checks files, hooks and cleanliness itself.
        plan = await asyncio.to_thread(agent_apply.make_plan, top, pinned["head"], report, question)
    except agent_apply.ApplyError as exc:
        emit(label(lang, "agent_not_applicable", reason=label(lang, exc.key)))
        return True
    names = ", ".join(sorted(plan.files))
    preview = label(lang, "agent_apply_preview", files=names, count=len(plan.files)) + "\n\n" + "\n".join(plan.diff)
    if session.stop.is_set() or not await confirm_apply(preview) or session.stop.is_set():
        emit(label(lang, "agent_declined"))
        return True
    try:
        commit = await asyncio.to_thread(agent_apply.apply, plan)
    except agent_apply.ApplyError as exc:
        emit(label(lang, "agent_apply_failed", reason=label(lang, exc.key)))
        return True
    session.recent = (pinned["alias"], tuple(sorted(plan.files)))  # names only, never text or keys
    emit(label(lang, "agent_applied", commit=commit, count=len(plan.files)))
    return True
