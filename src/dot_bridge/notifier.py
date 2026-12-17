"""Best-effort Paseo CLI completion notification sender for finished batches."""

from __future__ import annotations

import asyncio
import re
import subprocess
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .config import NotifySettings

NotifySender = Callable[["NotifySettings", str, str], Awaitable[None]]

_PASEO_AGENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def normalize_paseo_agent_id(value: str | None) -> str | None:
    """Validate and normalize an optional Paseo agent ID (prevents CLI option injection)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise TypeError("notify_paseo_agent_id must be a string.")
    stripped = value.strip()
    if not stripped:
        return None
    if not _PASEO_AGENT_ID_RE.fullmatch(stripped):
        raise ValueError(
            "notify_paseo_agent_id must be 1-128 chars of [A-Za-z0-9._-] starting with alphanumeric."
        )
    return stripped


def _format_cli_path(path: Path | str) -> str:
    raw = str(path)
    if any(ch.isspace() for ch in raw):
        return f"'{raw}'"
    return raw


def build_batch_notify_message(
    batch_id: str,
    *,
    completed_count: int,
    failed_count: int,
    cancelled_count: int = 0,
    config_path: Path | str | None = None,
) -> str:
    """Build a short completion message without task result bodies."""
    cfg = _format_cli_path(config_path if config_path is not None else "bridge.toml")
    counts_text = f"완료 {completed_count}, 실패 {failed_count}"
    if cancelled_count > 0:
        counts_text += f", 취소 {cancelled_count}"
    return (
        f"[dot-bridge] 배치 {batch_id} 끝남: {counts_text}. "
        f"회수: dot-bridge collect {batch_id} --config {cfg}"
    )


def build_paseo_send_command(paseo_cli: str, agent_id: str, message: str) -> list[str]:
    """Build non-blocking queued `paseo send` CLI invocation."""
    return [
        paseo_cli,
        "send",
        agent_id,
        "--no-wait",
        "--behavior",
        "queue",
        "--prompt",
        message,
    ]


def _send_sync(settings: NotifySettings, agent_id: str, message: str) -> None:
    cmd = build_paseo_send_command(settings.paseo_cli, agent_id, message)
    res = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=settings.timeout_seconds,
        check=False,
    )
    if res.returncode != 0:
        detail = (res.stderr or res.stdout or "").strip()
        raise RuntimeError(
            f"paseo send exited with {res.returncode}"
            + (f": {detail[:300]}" if detail else "")
        )


async def send_paseo_notification(settings: NotifySettings, agent_id: str, message: str) -> None:
    """Send a completion notification via Paseo CLI in a worker thread with configured timeout."""
    await asyncio.to_thread(_send_sync, settings, agent_id, message)
