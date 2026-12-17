"""Async SMTP Dotmail wake-up sender.

Passwords are read strictly from environment variables via SmtpSettings.resolve_password().
Emails carry only public batch metadata and wake-up instructions, never secrets or private data.
"""

from __future__ import annotations

import asyncio
import smtplib
import ssl
from collections.abc import Awaitable, Callable
from email.message import EmailMessage

from .config import SmtpSettings

MailSender = Callable[[SmtpSettings, str, str], Awaitable[None]]


def build_wake_email(batch_id: str, title: str, queued_count: int) -> tuple[str, str]:
    """Build a concise, non-sensitive wake-up subject and plain-text body for Cloud Dot."""
    clean_title = " ".join(title.split())[:100]
    subject = f"[dot-bridge] Wake batch {batch_id} ({queued_count} tasks): {clean_title}"
    body = (
        f"dot-bridge task batch is ready.\n\n"
        f"- batch_id: {batch_id}\n"
        f"- title: {clean_title}\n"
        f"- queued_tasks: {queued_count}\n\n"
        f"Action:\n"
        f"1. Call bridge_claim_tasks(batch_id=\"{batch_id}\", limit=6).\n"
        f"2. Load required skills via skill_read and approved reference files via repo_read_file.\n"
        f"3. Run up to 6 subagents in parallel (passing skill instructions and data excerpts).\n"
        f"4. Submit verified results via bridge_submit_result using each task's claim_token.\n"
        f"Do not reply to this email to report progress; use MCP tools only.\n"
    )
    return subject, body


def _send_sync(settings: SmtpSettings, subject: str, body: str) -> None:
    password = settings.resolve_password()
    if settings.username and not password:
        raise RuntimeError(
            f"SMTP password env var '{settings.password_env}' is empty or unset."
        )
    msg = EmailMessage()
    msg["From"] = settings.from_address
    msg["To"] = settings.to_dotmail
    msg["Subject"] = subject
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(body)

    ssl_context = ssl.create_default_context()
    if settings.security == "ssl":
        with smtplib.SMTP_SSL(
            settings.host, settings.port, timeout=15, context=ssl_context
        ) as client:
            if settings.username:
                client.login(settings.username, password)
            client.send_message(msg)
    else:
        with smtplib.SMTP(settings.host, settings.port, timeout=15) as client:
            client.ehlo()
            client.starttls(context=ssl_context)
            client.ehlo()
            if settings.username:
                client.login(settings.username, password)
            client.send_message(msg)


async def send_smtp_mail(settings: SmtpSettings, subject: str, body: str) -> None:
    await asyncio.to_thread(_send_sync, settings, subject, body)
