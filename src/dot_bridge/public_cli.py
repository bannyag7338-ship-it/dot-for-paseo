"""Public-edition CLI for dot-bridge (no personal review, repo sync or radar tools).

Self-contained on purpose: it does not import ``cli`` or the personal helper modules,
so a public tree without them still imports and runs. ``paseo init`` hands over to
``paseo_setup``; registration into Paseo is not offered here.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import queue
import sys
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from fastmcp import FastMCP

from .apps import create_admin_app, create_public_app
from .config import PilotIsolationError, Settings, pilot_isolation_issues
from .engine import DotBridgeEngine
from .pack import PackError, build_pack, root_entry, verify_result


def _admin_client(settings: Settings) -> httpx.Client:
    return httpx.Client(
        base_url=f"http://{settings.host}:{settings.admin_port}",
        headers={"Authorization": f"Bearer {settings.api_key}"},
        timeout=30.0,
        limits=httpx.Limits(max_keepalive_connections=0),
        trust_env=False,  # the admin key must never go through an environment proxy
    )


class _NonBlockingLogHandler(logging.Handler):
    """Wrap a target logging handler so a blocked stdout/stderr pipe never stalls the event loop."""

    def __init__(self, target: logging.Handler, *, maxsize: int = 2048) -> None:
        super().__init__(level=target.level)
        self._target = target
        self._queue: queue.Queue[logging.LogRecord | None] = queue.Queue(maxsize=maxsize)
        self._thread = threading.Thread(
            target=self._drain, name="dot-bridge-log-writer", daemon=True
        )
        self._thread.start()

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self._queue.put_nowait(record)
        except queue.Full:
            # Drop excess log lines instead of stalling the asyncio event loop.
            pass

    def _drain(self) -> None:
        while True:
            record = self._queue.get()
            if record is None:
                return
            # A broken handler must not stop the drain thread or log recursively.
            with contextlib.suppress(Exception):
                self._target.handle(record)

    def close(self) -> None:
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        super().close()


def _wrap_uvicorn_loggers_nonblocking() -> list[_NonBlockingLogHandler]:
    """Ensure uvicorn error/access StreamHandlers cannot block the asyncio loop on full pipes."""
    wrapped: list[_NonBlockingLogHandler] = []
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        log = logging.getLogger(name)
        new_handlers: list[logging.Handler] = []
        changed = False
        for handler in log.handlers:
            if isinstance(handler, _NonBlockingLogHandler):
                new_handlers.append(handler)
            else:
                nb = _NonBlockingLogHandler(handler)
                wrapped.append(nb)
                new_handlers.append(nb)
                changed = True
        if changed:
            log.handlers = new_handlers
    return wrapped


async def _serve_both(settings: Settings) -> None:
    engine = DotBridgeEngine(settings)
    public_app = create_public_app(settings, engine=engine, start_worker=True)
    admin_app = create_admin_app(settings, engine=engine)

    pub_server = uvicorn.Server(
        uvicorn.Config(
            public_app,
            host=settings.host,
            port=settings.public_port,
            log_level="info",
            lifespan="on",
        )
    )
    adm_server = uvicorn.Server(
        uvicorn.Config(
            admin_app,
            host=settings.host,
            port=settings.admin_port,
            log_level="info",
            lifespan="on",
        )
    )
    # Prevent duplicate signal handler conflicts when running two servers in one loop.
    pub_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    adm_server.install_signal_handlers = lambda: None  # type: ignore[method-assign]
    # Load uvicorn log config once up front, then wrap handlers so a full pipe cannot freeze the loop.
    pub_server.config.load()
    adm_server.config.load()
    wrapped_logs = _wrap_uvicorn_loggers_nonblocking()

    try:
        print(
            f"dot-bridge listening:\n"
            f"  public MCP/OAuth (tunnel target): http://{settings.host}:{settings.public_port}/mcp\n"
            f"  local admin API (loopback only):  http://{settings.host}:{settings.admin_port}/api\n",
            flush=True,
        )
    except OSError:
        pass
    try:
        await asyncio.gather(pub_server.serve(), adm_server.serve())
    except (KeyboardInterrupt, asyncio.CancelledError):
        pub_server.should_exit = True
        adm_server.should_exit = True
    finally:
        for nb in wrapped_logs:
            nb.close()


def _cmd_serve(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    try:
        asyncio.run(_serve_both(settings))
    except KeyboardInterrupt:
        pass
    return 0


def _cmd_enqueue(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    # --no-sync is accepted for compatibility; the public edition never syncs repositories.
    payload = json.loads(Path(args.file).read_text(encoding="utf-8-sig"))
    if args.request_id is not None:
        payload["request_id"] = args.request_id
    if args.persistent is not None:
        payload["persistent"] = args.persistent
    with _admin_client(settings) as client:
        resp = client.post("/api/batches", json=payload)
        resp.raise_for_status()
        print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    return 0


def _cmd_root_entry(args: argparse.Namespace) -> int:
    print(root_entry(Settings.from_file(args.config), args.alias, Path(args.folder)))
    return 0


def _cmd_pack(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    info = build_pack(
        settings,
        modify=args.modify,
        readonly=args.readonly,
        base=args.base,
        instructions_file=Path(args.instructions_file),
        acceptance_file=Path(args.acceptance_file) if args.acceptance_file else None,
        out=Path(args.out),
        title=args.title,
        notify_paseo_agent_id=args.notify_paseo_agent_id,
    )
    info["next"] = 'Review batch.json first. Then run enqueue with this --config and --file batch.json --no-sync --persistent.'
    print(json.dumps(info, ensure_ascii=False, indent=2))
    print(
        "Human review required: open batch.json and confirm nothing sensitive or local before enqueue. "
        "This command never dispatches. Enqueue it yourself after the review.",
        file=sys.stderr,
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    report = verify_result(settings, Path(args.manifest), Path(args.collect), args.task_id)
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    with _admin_client(settings) as client:
        if args.batch_id:
            resp = client.get(f"/api/batches/{args.batch_id}")
        else:
            resp = client.get("/api/batches")
        resp.raise_for_status()
        print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    return 0


def _cmd_wait(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    deadline = time.monotonic() + max(0.0, float(args.timeout))
    last_data: dict[str, Any] | None = None
    with _admin_client(settings) as client:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                if last_data is not None:
                    print(json.dumps(last_data, ensure_ascii=False, indent=2))
                return 2
            try:
                resp = client.get(
                    f"/api/batches/{args.batch_id}",
                    timeout=min(30.0, remaining),
                )
            except httpx.TransportError:
                remaining_err = deadline - time.monotonic()
                if remaining_err <= 0:
                    if last_data is not None:
                        print(json.dumps(last_data, ensure_ascii=False, indent=2))
                    return 2
                time.sleep(min(float(args.interval), remaining_err))
                continue
            resp.raise_for_status()
            last_data = resp.json()
            if last_data["status"] in ("completed", "failed", "cancelled"):
                print(json.dumps(last_data, ensure_ascii=False, indent=2))
                return 0 if last_data["status"] == "completed" else 1
            remaining_after = deadline - time.monotonic()
            if remaining_after <= 0:
                print(json.dumps(last_data, ensure_ascii=False, indent=2))
                return 2
            time.sleep(min(float(args.interval), remaining_after))


def _cmd_collect(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    with _admin_client(settings) as client:
        resp = client.get(f"/api/batches/{args.batch_id}")
        resp.raise_for_status()
        data = resp.json()
    summary = {
        "batch_id": data["batch_id"],
        "title": data["title"],
        "status": data["status"],
        "counts": data["counts"],
        "persistent": data.get("persistent"),
        "tasks": [
            {
                "task_id": t["task_id"],
                "seq": t["seq"],
                "title": t["title"],
                "status": t["status"],
                "persistent": t.get("persistent"),
                "result": t["result"],
                "sources": t["sources"],
                "unverified": t["unverified"],
                "error": t["error"],
            }
            for t in data["tasks"]
        ],
    }
    text = json.dumps(summary, ensure_ascii=False, indent=2)
    if args.manifest_out:
        # Only the bridge's metadata, never the worker's result, can supply the manifest.
        manifest = data.get("metadata", {}).get("coding")
        if not isinstance(manifest, dict) or data["batch_id"] != args.batch_id:
            raise PackError("No chat coding manifest for this batch")
        if not args.out or Path(args.out).resolve() == Path(args.manifest_out).resolve():
            raise PackError("Use two different new files for --out and --manifest-out")
        try:
            with Path(args.manifest_out).open("x", encoding="utf-8") as meta, Path(args.out).open("x", encoding="utf-8") as result:
                json.dump(manifest, meta, ensure_ascii=False, indent=2)
                result.write(text)
        except OSError as exc:
            raise PackError("Export failed; use two new writable files") from exc
        print("Wrote result and manifest. Run verify before using the result.")
    elif args.out:
        Path(args.out).write_text(text, encoding="utf-8")
        print(f"Wrote {args.out}")
    else:
        print(text)
    return 0


def _cmd_cancel(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config)
    with _admin_client(settings) as client:
        resp = client.post(f"/api/batches/{args.batch_id}/cancel")
        resp.raise_for_status()
        print(json.dumps(resp.json(), ensure_ascii=False, indent=2))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    settings = Settings.from_file(args.config, diagnose=True)
    issues = pilot_isolation_issues(settings)
    if not settings.all_redirect_uris:
        issues.append("redirect_uri / redirect_uris is empty (required before connecting ChatGPT OAuth).")
    if not settings.skills_dir.exists():
        issues.append(f"skills_dir does not exist: {settings.skills_dir}")
    for alias, path in settings.readonly_roots.items():
        if not path.exists():
            issues.append(f"readonly_roots.{alias} does not exist: {path}")
    if not settings.pilot.enabled and settings.smtp.enabled and settings.smtp.username and not settings.smtp.resolve_password():
        issues.append(f"SMTP enabled but env var {settings.smtp.password_env} is unset.")
    report = {
        "public_base_url": settings.public_base_url,
        "public_bind": f"http://{settings.host}:{settings.public_port}",
        "admin_bind": f"http://{settings.host}:{settings.admin_port}",
        "db_path": str(settings.db_path),
        "state_snapshot_path": str(settings.state_snapshot_path or ""),
        "redirect_uri_count": len(settings.all_redirect_uris),
        "smtp_enabled": settings.smtp.enabled,
        "notify_enabled": settings.notify.enabled,
        "max_active_tasks": settings.max_active_tasks,
        "pilot": settings.pilot.model_dump() if settings.pilot.enabled else {"enabled": False},
        "features": settings.effective_features.model_dump(),
        "issues": issues,
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if not issues else 1


def create_dispatcher_mcp(settings: Settings) -> FastMCP:
    """Build local Dispatcher stdio MCP server tools."""
    mcp = FastMCP("dot-bridge-dispatcher", version="0.1.0")

    def _request(method: str, path: str, **kwargs: Any) -> Any:
        with _admin_client(settings) as client:
            resp = client.request(method, path, **kwargs)
            resp.raise_for_status()
            return resp.json()

    @mcp.tool()
    def dispatcher_enqueue_batch(
        title: str,
        tasks: list[dict[str, Any]],
        instructions: str = "",
        channel: str = "default",
        notify_paseo_agent_id: str | None = None,
        request_id: str | None = None,
        persistent: bool | None = None,
    ) -> dict[str, Any]:
        """Register research tasks or a reviewed, owner-approved coding pack.

        For a pack, pass the fields of batch.json as arguments, not a path or wrapper.
        This sends the batch without a confirmation dialog.

        `persistent`: ask Cloud Dot to run in Persistent mode (omit to follow the server's
        default). This is only a request; Cloud Dot's own report is shown as
        `persistent.reported` ("unknown" if it never reported)."""
        payload: dict[str, Any] = {
            "title": title,
            "channel": channel,
            "instructions": instructions,
            "tasks": tasks,
        }
        if request_id is not None:
            payload["request_id"] = request_id
        if notify_paseo_agent_id is not None:
            payload["notify_paseo_agent_id"] = notify_paseo_agent_id
        if persistent is not None:
            payload["persistent"] = persistent
        return _request("POST", "/api/batches", json=payload)

    @mcp.tool()
    def dispatcher_get_batch(batch_id: str) -> dict[str, Any]:
        """Inspect batch status, task results, sources, unverified notes, and wake status."""
        return _request("GET", f"/api/batches/{batch_id}")

    @mcp.tool()
    def dispatcher_list_batches(limit: int = 20) -> dict[str, Any]:
        """List recent dispatched batches."""
        return _request("GET", "/api/batches", params={"limit": limit})

    @mcp.tool()
    def dispatcher_cancel_batch(batch_id: str) -> dict[str, Any]:
        """Cancel a queued or active batch."""
        return _request("POST", f"/api/batches/{batch_id}/cancel")

    @mcp.tool()
    def dispatcher_list_subscriptions() -> dict[str, Any]:
        """List active MCP Event subscriptions from Cloud Dot."""
        return _request("GET", "/api/subscriptions")

    return mcp


def _cmd_mcp_stdio(args: argparse.Namespace) -> int:
    """Expose local Dispatcher tools over stdio MCP for Paseo / Claude / Antigravity."""
    settings = Settings.from_file(args.config)
    mcp = create_dispatcher_mcp(settings)
    mcp.run(transport="stdio")
    return 0


def _setup_dir_exists(rest: list[str]) -> bool:
    """True when the --dir target of a setup run already exists (never printed)."""
    value = None
    for index, item in enumerate(rest):
        name, eq, inline = item.partition("=")
        if name == "--dir":
            value = inline if eq else (rest[index + 1] if index + 1 < len(rest) else None)
    try:
        return bool(value) and Path(value).exists()
    except (OSError, ValueError):
        return False


def _run_setup(rest: list[str]) -> int:
    """`paseo init ...`: arguments go to the quiet setup parser unchanged.

    An unexpected error or Ctrl+C outside the setup's own handling prints a fixed line, no traceback.
    If the target folder already exists the files may be half done: exit 3 (recovery needed), else 1.
    """
    from . import paseo_setup
    from . import paseo_setup_text as texts

    try:
        return int(paseo_setup.run(["init", *rest]))
    except BaseException as exc:  # noqa: BLE001 - fixed output only; Ctrl+C included
        code = "interrupted" if isinstance(exc, KeyboardInterrupt) else "internal-error"
        if isinstance(exc, SystemExit):
            code = "internal-error"
        incomplete = _setup_dir_exists(rest)
        messages = texts.TEXT[paseo_setup.scan_lang(rest)]
        line = messages["errors"].get("internal-error", "") if code == "internal-error" else ""
        tail = messages["incomplete" if incomplete else "unchanged"]
        try:
            sys.stdout.write(f"code={code}" + (" incomplete=1" if incomplete else "") + "\n")
            sys.stdout.write((line + "\n" if line else "") + tail + "\n")
            sys.stdout.flush()
        except (OSError, ValueError):
            pass
        return 3 if incomplete else 1


def _cmd_paseo(args: argparse.Namespace) -> int:
    return _run_setup(args.rest)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dot-bridge", description="Local-to-Cloud Dot MCP bridge (public edition)")
    sub = parser.add_subparsers(dest="command", required=True)

    p_serve = sub.add_parser("serve", help="Run the public MCP and local admin servers on the configured ports")
    p_serve.add_argument("--config", default="bridge.toml")
    p_serve.set_defaults(func=_cmd_serve)

    p_enq = sub.add_parser("enqueue", help="Enqueue a batch from a JSON file")
    p_enq.add_argument("--file", required=True)
    p_enq.add_argument("--config", default="bridge.toml")
    p_enq.add_argument("--no-sync", action="store_true", help="Accepted for compatibility. The public edition has no sync")
    p_enq.add_argument("--request-id")
    p_enq.add_argument("--persistent", action=argparse.BooleanOptionalAction, default=None,
                       help="Ask Cloud Dot for Persistent mode (default: server feature setting)")
    p_enq.set_defaults(func=_cmd_enqueue)

    p_root = sub.add_parser("root-entry", help="Print one line for [readonly_roots] without changing settings")
    p_root.add_argument("--alias", required=True)
    p_root.add_argument("--folder", required=True, help="Approved Git folder, including its readable contents")
    p_root.add_argument("--config", default="bridge.toml")
    p_root.set_defaults(func=_cmd_root_entry)

    p_pack = sub.add_parser("pack", help="Freeze approved tracked files at a base commit into a Cloud Dot batch (offline)")
    p_pack.add_argument("--modify", action="append", default=[], metavar="ALIAS:PATH", help="File Dot may change (repeatable)")
    p_pack.add_argument("--readonly", action="append", default=[], metavar="ALIAS:PATH", help="Read-only input file (repeatable)")
    p_pack.add_argument("--base", required=True, help="Full 40-hex base commit SHA")
    p_pack.add_argument("--instructions-file", required=True)
    p_pack.add_argument("--acceptance-file")
    p_pack.add_argument("--out", required=True, help="New output folder outside approved roots and the repository")
    p_pack.add_argument("--title", default="dot-pack")
    p_pack.add_argument("--notify-paseo-agent-id", dest="notify_paseo_agent_id",
                        help="Optional Paseo agent to notify on completion (same as enqueue batches)")
    p_pack.add_argument("--config", default="bridge.toml")
    p_pack.set_defaults(func=_cmd_pack)

    p_ver = sub.add_parser("verify", help="Verify a collected pack result against its manifest and git original (offline)")
    p_ver.add_argument("--manifest", required=True)
    p_ver.add_argument("--collect", required=True, help="JSON written by `collect --out`")
    p_ver.add_argument("--task-id", required=True)
    p_ver.add_argument("--config", default="bridge.toml")
    p_ver.set_defaults(func=_cmd_verify)

    p_st = sub.add_parser("status", help="Show batch or list of batches")
    p_st.add_argument("batch_id", nargs="?")
    p_st.add_argument("--config", default="bridge.toml")
    p_st.set_defaults(func=_cmd_status)

    p_wait = sub.add_parser("wait", help="Wait for a batch to finish")
    p_wait.add_argument("batch_id")
    p_wait.add_argument("--timeout", type=int, default=1800)
    p_wait.add_argument("--interval", type=float, default=5.0)
    p_wait.add_argument("--config", default="bridge.toml")
    p_wait.set_defaults(func=_cmd_wait)

    p_col = sub.add_parser("collect", help="Export collected task results and sources")
    p_col.add_argument("batch_id")
    p_col.add_argument("--out")
    p_col.add_argument("--manifest-out", help="Export a chat coding manifest alongside --out (both files must be new)")
    p_col.add_argument("--config", default="bridge.toml")
    p_col.set_defaults(func=_cmd_collect)

    p_can = sub.add_parser("cancel", help="Cancel a batch")
    p_can.add_argument("batch_id")
    p_can.add_argument("--config", default="bridge.toml")
    p_can.set_defaults(func=_cmd_cancel)

    p_doc = sub.add_parser("doctor", help="Validate bridge configuration")
    p_doc.add_argument("--config", default="bridge.toml")
    p_doc.set_defaults(func=_cmd_doctor)

    p_mcp = sub.add_parser("mcp-stdio", help="Run local Dispatcher stdio MCP server")
    p_mcp.add_argument("--config", default="bridge.toml")
    p_mcp.set_defaults(func=_cmd_mcp_stdio)

    p_paseo = sub.add_parser("paseo", help="Paseo setup: `paseo init` (see --help of that command)")
    p_paseo.add_argument("action", choices=["init"])
    p_paseo.add_argument("rest", nargs=argparse.REMAINDER)
    p_paseo.set_defaults(func=_cmd_paseo)

    return parser


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:2] == ["paseo", "init"]:
        # No argparse for setup arguments: values are never echoed, and its codes are fixed.
        return _run_setup(argv[2:])
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (PilotIsolationError, PackError) as exc:
        print(exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
