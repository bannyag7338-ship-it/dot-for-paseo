"""Core bridge engine coordinating task queue, MCP Events delivery, and SMTP fallback."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from contextlib import suppress
from typing import Any

import httpx

from . import idle_radar
from .config import Settings, require_pilot_isolation
from .errors import BridgeError
from .mailer import MailSender, build_wake_email, send_smtp_mail
from .notifier import NotifySender, build_batch_notify_message, send_paseo_notification
from .sandbox import ReadOnlySandbox
from .store import EVENT_NAME, EVENT_SCHEMA, BridgeStore
from .webhooks import post_webhook, signed_body, signing_key, validate_url

logger = logging.getLogger(__name__)

MAX_WEBHOOK_ATTEMPTS = 3
MAX_SMTP_ATTEMPTS = 3
DEFAULT_SUBSCRIPTION_TTL_SECONDS = 7 * 24 * 3600


class DotBridgeEngine:
    """Persistent single-owner task bridge engine."""

    def __init__(
        self,
        settings: Settings,
        *,
        webhook_post=post_webhook,
        mail_sender: MailSender = send_smtp_mail,
        notify_sender: NotifySender = send_paseo_notification,
        worker_poll_interval: float = 1.0,
    ) -> None:
        require_pilot_isolation(settings)
        self.settings = settings
        self.owner_user_id = settings.owner_user_id
        self.store = BridgeStore(
            settings.db_path,
            settings.storage_key,
            max_active_tasks=settings.max_active_tasks,
            default_lease_seconds=settings.default_lease_seconds,
            fallback_delay_seconds=settings.fallback_delay_seconds,
            owner_user_id=settings.owner_user_id,
            state_snapshot_path=settings.state_snapshot_path,
            pilot=settings.pilot,
            features=settings.features,
            idle_enabled=settings.idle_radar.enabled,
            pilot_identity=(
                str((settings.config_path or settings.db_path.parent.parent / "bridge.pilot.toml").resolve())
                if settings.pilot.enabled else None
            ),
        )
        self.sandbox = ReadOnlySandbox(
            settings.skills_dir,
            settings.readonly_roots,
            allow_untracked_roots=settings.allow_untracked_roots,
        )
        self.webhook_post = webhook_post
        self.mail_sender = mail_sender
        self.notify_sender = notify_sender
        self.worker_poll_interval = worker_poll_interval
        self._worker: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._next_idle_check = 0.0

    async def initialize(self) -> None:
        await self.store.initialize()

    async def start(self) -> None:
        await self.initialize()
        if self._worker is None:
            self._worker = asyncio.create_task(self._run_worker(), name="dot-bridge-worker")

    async def close(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            with suppress(asyncio.CancelledError):
                await self._worker
            self._worker = None

    def wake_worker(self) -> None:
        self._wake.set()

    # --- MCP Events backend interface ---

    async def list_events(self) -> list[dict[str, Any]]:
        return [EVENT_SCHEMA]

    def _subscription_identity(
        self, params: dict[str, Any], owner: str
    ) -> tuple[str, str, dict[str, Any]]:
        if owner != self.owner_user_id:
            raise BridgeError("forbidden", "This connection does not own the subscription.", 403)
        name = params.get("name")
        if name != EVENT_NAME:
            raise BridgeError("unknown_event", f"Unsupported event: {name}", 400)
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict) or set(arguments) - {"channel"}:
            raise BridgeError("invalid_arguments", "Only optional 'channel' argument is supported.", 400)
        channel = str(arguments.get("channel", "default"))
        if not channel or len(channel) > 128 or not re.fullmatch(r"[\w.-]+", channel):
            raise BridgeError("invalid_channel", "Invalid channel name.", 400)
        delivery = params.get("delivery") or {}
        if not isinstance(delivery, dict) or delivery.get("mode") != "webhook":
            raise BridgeError("invalid_delivery", "Webhook delivery is required.", 400)
        url = delivery.get("url", "")
        try:
            validate_url(url)
        except ValueError as exc:
            raise BridgeError("invalid_delivery", str(exc), 400) from exc
        identity = json.dumps(
            [owner, url, EVENT_NAME, {"channel": channel}],
            sort_keys=True,
            separators=(",", ":"),
        )
        sub_id = "sub_" + hashlib.sha256(identity.encode("utf-8")).hexdigest()
        return sub_id, channel, delivery

    async def subscribe(
        self, params: dict[str, Any], owner: str, *, grant_id: str | None = None
    ) -> dict[str, Any]:
        sub_id, channel, delivery = self._subscription_identity(params, owner)
        if params.get("cursor") is not None:
            raise BridgeError("replay_unsupported", "This event does not support cursor replay.", 400)
        secret = delivery.get("secret", "")
        try:
            signing_key(secret)
        except ValueError as exc:
            raise BridgeError("invalid_secret", str(exc), 400) from exc

        default_ttl_ms = DEFAULT_SUBSCRIPTION_TTL_SECONDS * 1000
        ttl_ms = params.get("ttlMs", default_ttl_ms)
        if ttl_ms is not None and (type(ttl_ms) is not int or ttl_ms <= 0):
            raise BridgeError("invalid_ttl", "ttlMs must be a positive integer or null.", 400)
        now = time.time()
        expires_at = now + min(ttl_ms if ttl_ms is not None else default_ttl_ms, default_ttl_ms) / 1000.0

        revoke_epoch = await self.store.get_revoke_epoch()
        existing = await self.store.get_subscription_secret(sub_id, owner)
        needs_challenge = not (
            existing is not None
            and existing["secret"] == secret
            and existing["verified_at"] > now - 300
        )
        if needs_challenge:
            challenge = secrets.token_urlsafe(32)
            body, headers = signed_body(
                sub_id,
                secret,
                f"verify_{secrets.token_hex(12)}",
                {"type": "verification", "challenge": challenge},
            )
            try:
                response = await self.webhook_post(delivery["url"], body, headers)
                echoed = response.json().get("challenge") if response.is_success else None
                if not isinstance(echoed, str) or not hmac.compare_digest(
                    echoed.encode("utf-8"), challenge.encode("utf-8")
                ):
                    raise ValueError("challenge_mismatch")
            except (httpx.HTTPError, OSError, TimeoutError, ValueError, AttributeError):
                raise BridgeError(
                    "challenge_failed",
                    "Webhook callback verification failed.",
                    400,
                    rpc_code=-32015,
                ) from None
            verified_at = time.time()
        else:
            verified_at = existing["verified_at"]

        return await self.store.upsert_subscription(
            subscription_id=sub_id,
            event_name=EVENT_NAME,
            owner=owner,
            grant_id=grant_id,
            channel=channel,
            delivery_url=delivery["url"],
            secret=secret,
            expires_at=expires_at,
            verified_at=verified_at,
            expected_revoke_epoch=revoke_epoch,
        )

    async def unsubscribe(self, params: dict[str, Any], owner: str) -> dict[str, Any]:
        sub_id, _, _ = self._subscription_identity(params, owner)
        await self.store.delete_subscription_by_id(sub_id, owner)
        return {}

    async def revoke_subscriptions(self, grant_id: str | None = None) -> None:
        await self.store.revoke_all_subscriptions(self.owner_user_id, grant_id=grant_id)

    # --- Dispatcher / Admin actions ---

    async def enqueue_batch(
        self,
        *,
        title: str,
        tasks: list[dict[str, Any]],
        channel: str = "default",
        instructions: str = "",
        metadata: dict[str, Any] | None = None,
        notify_paseo_agent_id: str | None = None,
        request_id: str | None = None,
        persistent: bool | None = None,
    ) -> dict[str, Any]:
        batch = await self.store.create_batch(
            title=title,
            tasks=tasks,
            channel=channel,
            instructions=instructions,
            metadata=metadata,
            request_id=request_id,
            notify_paseo_agent_id=notify_paseo_agent_id,
            owner=self.owner_user_id,
            fallback_delay_seconds=self.settings.fallback_delay_seconds,
            persistent=persistent,
        )
        self.wake_worker()
        return batch

    # --- Background worker (MCP Events + delayed/immediate SMTP fallback) ---

    async def process_once(self) -> bool:
        """Process at most one webhook delivery, SMTP fallback, and completion notification."""
        did_work = False

        delivery = await self.store.claim_due_delivery()
        if delivery is not None:
            did_work = True
            await self._deliver_webhook(delivery)

        if self.settings.smtp.enabled:
            fallback = await self.store.claim_due_smtp_fallback(
                cooldown_seconds=self.settings.smtp_cooldown_seconds
            )
            if fallback is not None:
                did_work = True
                await self._send_fallback_mail(fallback)

        if self.settings.notify.enabled:
            batch_notify = await self.store.claim_due_batch_notification()
            if batch_notify is not None:
                did_work = True
                await self._send_batch_notification(batch_notify)

        if not did_work and self.store.idle_enabled and time.monotonic() >= self._next_idle_check:
            self._next_idle_check = time.monotonic() + idle_radar.POLL
            return await self.store.try_idle_radar() is not None
        return did_work

    async def _deliver_webhook(self, delivery: dict[str, Any]) -> None:
        if (delivery["batch_id"].startswith(idle_radar.PREFIX)
                and not await self.store.idle_delivery_current(delivery)):
            return
        attempts = delivery["attempts"] + 1
        try:
            body, headers = signed_body(
                delivery["subscription_id"],
                delivery["secret"],
                delivery["delivery_id"],
                delivery["payload"],
                old_secret=delivery.get("old_secret"),
            )
            response = await self.webhook_post(delivery["delivery_url"], body, headers)
            if 200 <= response.status_code < 300:
                await self.store.mark_delivery_result(
                    delivery_id=delivery["delivery_id"],
                    batch_id=delivery["batch_id"],
                    success=True,
                    attempts=attempts,
                )
                return
            if response.status_code in (404, 410):
                await self.store.mark_delivery_result(
                    delivery_id=delivery["delivery_id"],
                    batch_id=delivery["batch_id"],
                    success=False,
                    attempts=attempts,
                    error=f"HTTP {response.status_code}",
                    drop_subscription_id=delivery["subscription_id"],
                )
                return
            error_msg = f"HTTP {response.status_code}"
        except (httpx.HTTPError, OSError, TimeoutError, ValueError) as exc:
            error_msg = f"{type(exc).__name__}: {exc}"

        retry_delay = (2.0 ** attempts) if attempts < MAX_WEBHOOK_ATTEMPTS else None
        await self.store.mark_delivery_result(
            delivery_id=delivery["delivery_id"],
            batch_id=delivery["batch_id"],
            success=False,
            attempts=attempts,
            error=error_msg[:500],
            retry_delay=retry_delay,
        )

    async def _send_fallback_mail(self, fallback: dict[str, Any]) -> None:
        recipient = self.settings.smtp.recipient_for_channel(fallback.get("channel", "default"))
        if not recipient:
            await self.store.mark_smtp_result(
                batch_id=fallback["batch_id"],
                wake_epoch=fallback["wake_epoch"],
                success=False,
                error="No Dotmail recipient configured for channel.",
                retry_delay=None,
            )
            return
        effective_smtp = (
            self.settings.smtp
            if recipient == self.settings.smtp.to_dotmail
            else self.settings.smtp.model_copy(update={"to_dotmail": recipient})
        )
        subject, body = build_wake_email(
            fallback["batch_id"], fallback["title"], fallback["queued_count"]
        )
        try:
            await self.mail_sender(effective_smtp, subject, body)
        except Exception as exc:  # noqa: BLE001 — SMTP/mail_sender failures must be logged and retried
            logger.warning("SMTP Dotmail fallback failed for %s: %s", fallback["batch_id"], exc)
            attempts = fallback["smtp_attempts"]
            retry_delay = (15.0 * attempts) if attempts < MAX_SMTP_ATTEMPTS else None
            await self.store.mark_smtp_result(
                batch_id=fallback["batch_id"],
                wake_epoch=fallback["wake_epoch"],
                success=False,
                error=f"{type(exc).__name__}: {exc}"[:500],
                retry_delay=retry_delay,
            )
            return

        # Mail was accepted by SMTP; never re-send even if local DB recording fails transiently.
        for record_try in range(3):
            try:
                await self.store.mark_smtp_result(
                    batch_id=fallback["batch_id"],
                    wake_epoch=fallback["wake_epoch"],
                    success=True,
                )
                return
            except Exception:
                logger.exception(
                    "SMTP accepted for %s but recording wake_log failed (try %d/3)",
                    fallback["batch_id"],
                    record_try + 1,
                )
                await asyncio.sleep(0.1)

    async def _send_batch_notification(self, item: dict[str, Any]) -> None:
        message = build_batch_notify_message(
            item["batch_id"],
            completed_count=item["completed_count"],
            failed_count=item["failed_count"],
            cancelled_count=item["cancelled_count"],
            config_path=self.settings.config_path,
        )
        try:
            await self.notify_sender(
                self.settings.notify,
                item["notify_paseo_agent_id"],
                message,
            )
        except Exception as exc:  # noqa: BLE001 — completion notify errors must not affect bridge state
            logger.warning(
                "Paseo completion notification failed for batch %s (agent %s): %s",
                item["batch_id"],
                item["notify_paseo_agent_id"],
                exc,
            )
            try:
                await self.store.mark_batch_notify_result(
                    batch_id=item["batch_id"],
                    success=False,
                    error=f"{type(exc).__name__}: {exc}"[:500],
                )
            except Exception:
                logger.exception(
                    "Failed to record Paseo notify error for %s",
                    item["batch_id"],
                )
            return

        # CLI send succeeded; keep notify_status='sending' safe even if recording transiently fails.
        for record_try in range(3):
            try:
                await self.store.mark_batch_notify_result(
                    batch_id=item["batch_id"],
                    success=True,
                )
                return
            except Exception:
                logger.exception(
                    "Paseo notification sent for %s but recording DB status failed (try %d/3)",
                    item["batch_id"],
                    record_try + 1,
                )
                await asyncio.sleep(0.1)

    async def _run_worker(self) -> None:
        while True:
            try:
                while await self.process_once():
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("dot-bridge background worker iteration failed")
            self._wake.clear()
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.worker_poll_interval)
            except TimeoutError:
                pass
