"""Public-edition setup for one Windows user: ``init`` prepares a NEW app folder.

Run as ``python -I -m dot_bridge.paseo_setup init ...``. Without ``--approve``
it only previews and changes nothing. With the approval code of the exact plan
it creates one new folder (current user + SYSTEM ACL from the first moment),
then bridge.toml (server) and chat.toml (three keys for the ACP chat adapter).
An existing folder, config, key or database is never reused or overwritten.

Success means the files are ready. It does not mean a connection, a
subscription or a reply works. The folder protects against other Windows
users only: any program running as the same user can read it.

Output is fixed codes, fixed short text and port numbers. Paths, keys, argument
values and exception text are never printed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import socket
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from . import paseo_setup_text as text
from .paseo_setup_win import Fail

MARKER = "INCOMPLETE.txt"
BRIDGE_FILE = "bridge.toml"
CHAT_FILE = "chat.toml"
CALLBACK_HOSTS = ("chatgpt.com", "chat.openai.com")
# Used by the existing bridge, the pilot, and the Paseo daemon: never reuse.
RESERVED_PORTS = frozenset({6767, 8765, 8766, 18765, 18766})
LOCAL_TLDS = frozenset({"local", "localhost", "internal", "lan", "home", "corp", "invalid"})
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TLD = re.compile(r"[a-z]{2,24}|xn--[a-z0-9-]{1,55}")
CALLBACK_PATH = re.compile(r"/[A-Za-z0-9._~%/-]+")
OPTIONS = ("dir", "origin", "callback", "public-port", "admin-port", "lang", "approve")


@dataclass(frozen=True)
class Plan:
    directory: Path
    origin: str
    callback: str
    public_port: int
    admin_port: int
    lang: str


# ---------------------------------------------------------------- validation


def check_origin(value: str) -> str:
    """Own public HTTPS origin: https://name[:port], a real DNS name, nothing else."""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or " " in value:
        raise Fail("origin-invalid")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise Fail("origin-invalid") from None
    host = parsed.hostname or ""
    labels = host.split(".")
    if (
        parsed.scheme != "https"
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
        or "@" in parsed.netloc
        or parsed.netloc != parsed.netloc.lower()
        or len(host) > 253
        or len(labels) < 2
        or not all(LABEL.fullmatch(label) for label in labels)
        or not TLD.fullmatch(labels[-1])
        or labels[-1] in LOCAL_TLDS
        or (port is not None and not 1 <= port <= 65535)
    ):
        raise Fail("origin-invalid")
    return "https://" + host + ("" if port in (None, 443) else f":{port}")


def check_callback(value: str) -> str:
    """One exact ChatGPT HTTPS callback: allowed host, a path, no query, fragment or port."""
    if not isinstance(value, str) or not value.isascii() or not value.isprintable() or " " in value:
        raise Fail("callback-invalid")
    parsed = urlsplit(value)
    try:
        port = parsed.port
    except ValueError:
        raise Fail("callback-invalid") from None
    if (
        parsed.scheme != "https"
        or parsed.hostname not in CALLBACK_HOSTS
        or port not in (None, 443)
        or "@" in parsed.netloc
        or parsed.query
        or parsed.fragment
        or ";" in value
        or not CALLBACK_PATH.fullmatch(parsed.path)
        or ".." in parsed.path
        or "//" in parsed.path
        or parsed.path == "/"
        or len(value) > 512
        or value not in (f"https://{parsed.hostname}{parsed.path}", f"https://{parsed.hostname}:443{parsed.path}")
    ):
        raise Fail("callback-invalid")
    return f"https://{parsed.hostname}{parsed.path}"


def check_port(value: str) -> int:
    if not isinstance(value, str) or not value.isascii() or not value.isdigit() or len(value) > 5:
        raise Fail("port-invalid")
    port = int(value)
    if not 1024 <= port <= 65535 or port in RESERVED_PORTS:
        raise Fail("port-invalid")
    return port


def port_free(port: int) -> bool:
    """Local check only: bind and close on loopback. Nothing leaves this machine."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        try:
            probe.bind(("127.0.0.1", port))
        except OSError:
            return False
    return True


# ---------------------------------------------------------------- arguments


def scan_lang(argv: list[str]) -> str:
    """The last valid ``--lang`` anywhere, so every message uses one language."""
    lang = text.KO
    for index, item in enumerate(argv):
        name, eq, value = item.partition("=")
        if name != "--lang":
            continue
        if not eq and index + 1 < len(argv):
            value = argv[index + 1]
        if value in text.LANGS:
            lang = value
    return lang


def parse(argv: list[str]) -> tuple[str, dict[str, str], str]:
    """(command, options, language). Exact option names only."""
    lang = scan_lang(argv)
    command = argv[0] if argv else ""
    if command in ("-h", "--help") or any(item in ("-h", "--help") for item in argv[1:]):
        return "help", {}, lang
    options: dict[str, str] = {}
    failed = False
    rest = argv[1:]
    index = 0
    while index < len(rest):
        name, eq, value = rest[index].partition("=")
        key = name[2:] if name.startswith("--") else ""
        if key not in OPTIONS or key in options:
            failed = True
            index += 1
            continue
        if not eq:
            if index + 1 < len(rest) and not rest[index + 1].startswith("--"):
                index += 1
                value = rest[index]
            else:
                failed = True
                index += 1
                continue
        if not value or (key == "lang" and value not in text.LANGS):
            failed = True
        options[key] = value
        index += 1
    if failed or command != "init":
        return "invalid", {}, lang
    return "init", options, lang


def build_plan(options: dict[str, str], lang: str) -> Plan:
    from . import paseo_setup_win as win

    if not all(key in options for key in OPTIONS[:5]):
        raise Fail("args-invalid")
    directory = win.local_path(options["dir"])
    if len(directory.parts) < 3:
        raise Fail("path-invalid")
    origin = check_origin(options["origin"])
    callback = check_callback(options["callback"])
    public_port = check_port(options["public-port"])
    admin_port = check_port(options["admin-port"])
    if public_port == admin_port:
        raise Fail("port-invalid")
    return Plan(directory, origin, callback, public_port, admin_port, lang)


def approval_code(plan: Plan, parent) -> str:
    """Binds target, verified parent identity, addresses, ports and language."""
    body = json.dumps(
        {
            "v": 1,
            "dir": str(plan.directory).lower(),
            "parent": [parent.volume, parent.index],
            "origin": plan.origin,
            "callback": plan.callback,
            "ports": [plan.public_port, plan.admin_port],
            "lang": plan.lang,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(body.encode("ascii")).hexdigest()[:16]


# ---------------------------------------------------------------- file text


def _q(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def new_keys() -> dict[str, str]:
    from cryptography.fernet import Fernet

    keys = {
        "owner_key": secrets.token_urlsafe(32),
        "api_key": secrets.token_urlsafe(32),
        "storage_key": Fernet.generate_key().decode("ascii"),
        "chat_key": secrets.token_urlsafe(32),
    }
    if len(set(keys.values())) != 4:
        raise Fail("verify-failed")
    return keys


def render_bridge(plan: Plan, keys: dict[str, str]) -> str:
    return "\n".join(
        [
            f"public_base_url = {_q(plan.origin)}",
            f"redirect_uri = {_q(plan.callback)}",
            'client_id = "dot-bridge"',
            'owner_user_id = "owner"',
            f"owner_key = {_q(keys['owner_key'])}",
            f"api_key = {_q(keys['api_key'])}",
            f"storage_key = {_q(keys['storage_key'])}",
            f"chat_key = {_q(keys['chat_key'])}",
            'host = "127.0.0.1"',
            f"public_port = {plan.public_port}",
            f"admin_port = {plan.admin_port}",
            'db_path = "data/bridge.sqlite3"',
            'skills_dir = "skills"',
            'state_snapshot_path = ""',
            "allow_untracked_roots = []",
            "",
            "[readonly_roots]",
            "",
            "[smtp]",
            "enabled = false",
            "",
            "[notify]",
            "enabled = false",
            "",
            "[idle_radar]",
            "enabled = false",
            "",
            "[features]",
            "persistent_mode = true",
            "",
        ]
    )


def render_chat(plan: Plan, keys: dict[str, str]) -> str:
    return "\n".join(
        ['host = "127.0.0.1"', f"admin_port = {plan.admin_port}", f"chat_key = {_q(keys['chat_key'])}", ""]
    )


def cross_check(directory: Path, plan: Plan, keys: dict[str, str]) -> None:
    """The files are read back with the product's own loaders and compared to the plan."""
    from .config import Settings, read_acp_minimal

    settings = Settings.from_file(directory / BRIDGE_FILE)
    ok = (
        settings.public_base_url == plan.origin
        and settings.all_redirect_uris == [plan.callback]
        and settings.host == "127.0.0.1"
        and (settings.public_port, settings.admin_port) == (plan.public_port, plan.admin_port)
        and settings.owner_key == keys["owner_key"]
        and settings.api_key == keys["api_key"]
        and settings.storage_key == keys["storage_key"]
        and settings.chat_key == keys["chat_key"]
        and not settings.smtp.enabled
        and not settings.notify.enabled
        and not settings.idle_radar.enabled
        and not settings.pilot.enabled
        and settings.features.persistent_mode
        and settings.effective_features.persistent_mode
        and settings.readonly_roots == {}
        and settings.allow_untracked_roots == []
        and settings.state_snapshot_path is None
        and settings.db_path == (directory / "data" / "bridge.sqlite3").resolve()
        and settings.skills_dir == (directory / "skills").resolve()
        and read_acp_minimal(directory / CHAT_FILE)
        == ("127.0.0.1", plan.admin_port, keys["chat_key"])
    )
    if not ok:
        raise Fail("verify-failed")


# ---------------------------------------------------------------- run


def apply(plan: Plan, parent) -> None:
    from . import paseo_setup_win as win

    keys = new_keys()
    folder = win.PrivateDir(plan.directory)
    try:
        folder.create(parent)
        folder.write_new(MARKER, b"incomplete\n")
        folder.make_dir("data")
        folder.make_dir("skills")
        for name, body in (
            (BRIDGE_FILE, render_bridge(plan, keys)),
            (CHAT_FILE, render_chat(plan, keys)),
        ):
            folder.write_new(name, body.encode("ascii"))
        cross_check(plan.directory, plan, keys)
        folder.remove_file(MARKER)
    except BaseException as exc:
        folder.close()
        # made = the folder exists, so it must be reported as incomplete.
        raise _Partial(folder.made, exc.code if isinstance(exc, Fail) else "internal-error") from None
    folder.close()


class _Partial(Exception):
    def __init__(self, made: bool, code: str) -> None:
        super().__init__()
        self.made = made
        self.code = code


def emit(*lines: str) -> None:
    sys.stdout.buffer.write(("\n".join(lines) + "\n").encode("utf8"))
    sys.stdout.buffer.flush()


def fail(code: str, lang: str, *, incomplete: bool = False) -> int:
    messages = text.TEXT[lang]
    if code not in messages["errors"]:
        code = "internal-error"
    emit(
        f"code={code}" + (" incomplete=1" if incomplete else ""),
        messages["errors"][code],
        messages["incomplete" if incomplete else "unchanged"],
    )
    return 3 if incomplete else 1


def run(argv: list[str]) -> int:
    command, options, lang = parse(argv)
    messages = text.TEXT[lang]
    if command == "help":
        emit(messages["help"])
        return 0
    if command != "init":
        return emit_args(lang)
    try:
        if os.name != "nt":
            raise Fail("windows-only")
        from . import paseo_setup_win as win

        plan = build_plan(options, lang)
        parent = win.check_parent(plan.directory.parent)
        if win.path_exists(plan.directory):
            raise Fail("exists")
        for port in (plan.public_port, plan.admin_port):
            if not port_free(port):
                raise Fail("port-busy")
        code = approval_code(plan, parent)
        approve = options.get("approve")
        if approve is None:
            emit(
                f"code=preview approve={code} public_port={plan.public_port}"
                f" admin_port={plan.admin_port}",
                messages["preview"].format(code=code),
                messages["unchanged"],
            )
            return 0
        if not secrets.compare_digest(approve.encode("utf8"), code.encode("ascii")):
            raise Fail("approval-mismatch")
        try:
            apply(plan, parent)
        except _Partial as partial:
            return fail(partial.code, lang, incomplete=partial.made)
    except Fail as exc:
        return fail(exc.code, lang)
    except Exception:
        return fail("internal-error", lang)
    emit(
        f"code=ready public_port={plan.public_port} admin_port={plan.admin_port}"
        f" files={BRIDGE_FILE},{CHAT_FILE}",
        messages["ready"],
    )
    return 0


def emit_args(lang: str) -> int:
    return fail("args-invalid", lang)


def main() -> int:
    return run(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
