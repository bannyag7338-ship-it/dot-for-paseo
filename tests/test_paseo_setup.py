"""Public setup command: validation, preview, approval, creation, failures.

Offline and synthetic: every folder lives under pytest's temporary directory.
No real user home, settings, daemon, database or key is read. The only sockets
are loopback binds on this machine, and no process is started except the
isolated ACP checks in test_paseo_setup_acp.py.
"""

from __future__ import annotations

import os
import re
import socket
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from dot_bridge import paseo_setup as setup
from dot_bridge import paseo_setup_text as texts
from dot_bridge.paseo_setup_win import Fail

IS_WINDOWS = os.name == "nt"
win_only = pytest.mark.skipif(not IS_WINDOWS, reason="Win32 시험은 Windows 전용")
ORIGIN = "https://bridge.example.com"
CALLBACK = "https://chatgpt.com/connector/oauth/cb123"
KOREAN = re.compile("[가-힣]")


def free_ports(count=2):
    socks = []
    try:
        for _ in range(count):
            s = socket.socket()
            s.bind(("127.0.0.1", 0))
            socks.append(s)
        return [s.getsockname()[1] for s in socks]
    finally:
        for s in socks:
            s.close()


def argv(target, public=31001, admin=31002, **extra):
    base = {
        "dir": str(target),
        "origin": ORIGIN,
        "callback": CALLBACK,
        "public-port": str(public),
        "admin-port": str(admin),
    }
    base.update(extra)
    out = ["init"]
    for key, value in base.items():
        if value is not None:
            out += [f"--{key}", str(value)]
    return out


@pytest.fixture
def ports():
    # Ports that are free now and above the reserved range.
    while True:
        a, b = free_ports()
        if a >= 1024 and b >= 1024 and a != b and not {a, b} & setup.RESERVED_PORTS:
            return a, b


@pytest.fixture
def parent(tmp_path):
    path = tmp_path / "base"
    path.mkdir()
    return path


def run(capsysbinary, args):
    code = setup.run(args)
    out = capsysbinary.readouterr().out.decode("utf8")
    return code, out


def approve_code(out):
    return re.search(r"approve=([0-9a-f]{16})", out).group(1)


def listing(path):
    return sorted(p.name for p in path.iterdir())


# ---------------------------------------------------------------- pure checks


@pytest.mark.parametrize(
    "value",
    [
        "https://bridge.example.com",
        "https://bridge.example.com/",
        "https://a.b.example.org:8443",
        "https://BRIDGE.example.com".lower(),
    ],
)
def test_origin_accepts_real_https_origins(value):
    assert setup.check_origin(value).startswith("https://")


@pytest.mark.parametrize(
    "value",
    [
        "http://bridge.example.com",
        "https://localhost",
        "https://127.0.0.1",
        "https://[::1]",
        "https://10.0.0.5",
        "https://example",
        "https://bridge.local",
        "https://bridge.example.com/path",
        "https://bridge.example.com?x=1",
        "https://bridge.example.com#f",
        "https://user@bridge.example.com",
        "https://bridge.example.com:0",
        "https://bridge.example.com:99999",
        "https://Bridge.example.com",
        "https://브리지.example.com",
        "https://bridge.example.com ",
        "https://bridge.example.com\n",
        "https://-bad.example.com",
        "",
        None,
    ],
)
def test_origin_rejects_everything_else(value):
    with pytest.raises(Fail) as caught:
        setup.check_origin(value)
    assert caught.value.code == "origin-invalid"


def test_origin_drops_default_port_only():
    assert setup.check_origin("https://bridge.example.com:443") == ORIGIN
    assert setup.check_origin("https://bridge.example.com:8443").endswith(":8443")


@pytest.mark.parametrize(
    "value",
    [
        "http://chatgpt.com/connector/oauth/x",
        "https://evil.example.com/connector/oauth/x",
        "https://chatgpt.com.evil.com/connector/oauth/x",
        "https://chatgpt.com@evil.com/connector/oauth/x",
        "https://chatgpt.com/",
        "https://chatgpt.com",
        "https://chatgpt.com/connector/oauth/x?next=1",
        "https://chatgpt.com/connector/oauth/x#f",
        "https://chatgpt.com/connector/../oauth/x",
        "https://chatgpt.com//oauth",
        "https://chatgpt.com/connector/oauth/x;y",
        "https://chatgpt.com:8443/connector/oauth/x",
        "https://chatgpt.com/connector/oauth/x y",
        "https://chatgpt.com/connector/*",
        "https://chatgpt.com/연결",
        "",
        None,
    ],
)
def test_callback_rejects_everything_but_one_exact_chatgpt_url(value):
    with pytest.raises(Fail) as caught:
        setup.check_callback(value)
    assert caught.value.code == "callback-invalid"


def test_callback_accepts_known_hosts_only():
    assert setup.check_callback(CALLBACK) == CALLBACK
    assert setup.check_callback("https://chat.openai.com/aip/g-1/oauth/callback")
    assert setup.check_callback("https://chatgpt.com:443/connector/oauth/x") == (
        "https://chatgpt.com/connector/oauth/x"
    )


@pytest.mark.parametrize(
    "value", ["0", "80", "1023", "65536", "-1", "８００００", "1e4", "8765", "8766", "6767", "", " 3000", "00031001x"]
)
def test_port_rejects_reserved_privileged_and_odd_values(value):
    with pytest.raises(Fail) as caught:
        setup.check_port(value)
    assert caught.value.code == "port-invalid"


def test_port_accepts_plain_digits():
    assert setup.check_port("31001") == 31001


@pytest.mark.parametrize(
    "args,command",
    [
        ([], "invalid"),
        (["setup"], "invalid"),
        (["init", "--dir"], "invalid"),
        (["init", "--dir", "--origin", "x"], "invalid"),
        (["init", "--dir", "a", "--dir", "b"], "invalid"),
        (["init", "--unknown", "x"], "invalid"),
        (["init", "--di", "x"], "invalid"),
        (["init", "--lang", "fr"], "invalid"),
        (["init", "--dir="], "invalid"),
        (["init", "positional"], "invalid"),
        (["--help"], "help"),
        (["-h"], "help"),
        (["init", "--help"], "help"),
    ],
)
def test_parse_is_strict(args, command):
    assert setup.parse(args)[0] == command


def test_parse_reads_both_option_forms_and_last_language():
    command, options, lang = setup.parse(["init", "--dir=C:\\x\\y", "--origin", "o", "--lang=en"])
    assert command == "init" and options["dir"] == "C:\\x\\y" and lang == "en"


def test_language_survives_an_argument_error():
    assert setup.parse(["init", "--bogus", "x", "--lang", "en"])[2] == "en"
    assert setup.parse(["--help", "--lang=en"])[2] == "en"


def test_messages_are_short_paired_and_free_of_middle_dots():
    ko, en = texts.TEXT["ko"], texts.TEXT["en"]
    assert set(ko) == set(en) and set(ko["errors"]) == set(en["errors"])
    blob = repr(texts.TEXT)
    assert not any(ch in blob for ch in "·•∙・")
    assert all(len(v) <= 160 for v in en["errors"].values())
    assert all(not KOREAN.search(v) for v in en["errors"].values())
    assert not KOREAN.search(en["ready"] + en["preview"] + en["incomplete"] + en["help"])


def test_every_failure_code_used_by_the_modules_has_text():
    import inspect

    from dot_bridge import paseo_setup_win as win

    used = set()
    for module in (setup, win):
        used |= set(re.findall(r'Fail\("([a-z-]+)"\)', inspect.getsource(module)))
    assert used <= set(texts.TEXT["ko"]["errors"])


def test_rendered_files_have_exact_shape(ports):
    plan = setup.Plan(Path("C:/x/y"), ORIGIN, CALLBACK, ports[0], ports[1], "ko")
    keys = {"owner_key": "o" * 43, "api_key": "a" * 43, "storage_key": "s" * 44, "chat_key": "c" * 43}
    chat = tomllib.loads(setup.render_chat(plan, keys))
    assert chat == {"host": "127.0.0.1", "admin_port": ports[1], "chat_key": "c" * 43}
    bridge = tomllib.loads(setup.render_bridge(plan, keys))
    for off in ("smtp", "notify", "idle_radar"):
        assert bridge[off] == {"enabled": False}
    assert bridge["features"] == {"persistent_mode": True}
    assert bridge["readonly_roots"] == {} and bridge["allow_untracked_roots"] == []
    assert bridge["state_snapshot_path"] == "" and bridge["redirect_uri"] == CALLBACK


# ---------------------------------------------------------------- Windows flow


@win_only
def test_preview_changes_nothing_and_shows_only_code_and_ports(capsysbinary, parent, ports):
    target = parent / "app"
    before = listing(parent)
    code, out = run(capsysbinary, argv(target, *ports))
    assert code == 0 and listing(parent) == before and not target.exists()
    assert "code=preview" in out and approve_code(out)
    assert str(parent) not in out and "chat_key" not in out and CALLBACK not in out


@win_only
def test_apply_needs_the_exact_code(capsysbinary, parent, ports):
    target = parent / "app"
    code, out = run(capsysbinary, argv(target, *ports))
    good = approve_code(out)
    for bad in ("0" * 16, good[:-1], good.upper() if good.upper() != good else "x" * 16, "", good + "0"):
        code, out = run(capsysbinary, argv(target, *ports, approve=bad))
        assert code == 1 and not target.exists(), bad
    # Any change in the plan changes the code.
    code, out = run(capsysbinary, argv(target, ports[0], ports[1], lang="en"))
    assert approve_code(out) != good
    code, out = run(capsysbinary, argv(parent / "other", *ports))
    assert approve_code(out) != good
    other = [p for p in free_ports() if p not in ports][0]
    code, out = run(capsysbinary, argv(target, other, ports[1]))
    assert approve_code(out) != good
    assert not target.exists()


@win_only
@pytest.mark.parametrize("lang", ["ko", "en"])
def test_apply_creates_the_folder_contract(capsysbinary, parent, ports, lang):
    from dot_bridge import paseo_setup_win as win
    from dot_bridge.config import Settings, read_acp_minimal

    target = parent / "app"
    extra = {"lang": lang}
    code, out = run(capsysbinary, argv(target, *ports, **extra))
    approve = approve_code(out)
    code, out = run(capsysbinary, argv(target, *ports, approve=approve, **extra))
    assert code == 0 and "code=ready" in out and f"public_port={ports[0]}" in out
    assert (KOREAN.search(out) is None) == (lang == "en")
    assert listing(target) == ["bridge.toml", "chat.toml", "data", "skills"]
    assert not (target / setup.MARKER).exists()
    assert list((target / "data").iterdir()) == [] and list((target / "skills").iterdir()) == []

    bridge = tomllib.loads((target / "bridge.toml").read_text("ascii"))
    chat = tomllib.loads((target / "chat.toml").read_text("ascii"))
    assert set(chat) == {"host", "admin_port", "chat_key"}
    assert chat["chat_key"] == bridge["chat_key"] and chat["admin_port"] == bridge["admin_port"]
    keys = [bridge[k] for k in ("owner_key", "api_key", "storage_key", "chat_key")]
    assert len(set(keys)) == 4
    settings = Settings.from_file(target / "bridge.toml")
    assert settings.all_redirect_uris == [CALLBACK] and settings.public_base_url == ORIGIN
    assert settings.public_port != settings.admin_port
    assert read_acp_minimal(target / "chat.toml") == ("127.0.0.1", ports[1], bridge["chat_key"])
    for key in keys:
        assert key not in out

    # Protected ACL on the folder, its sub-folders and both files.
    folder = win.PrivateDir(target)
    handle = win._open(target, win.READ_CONTROL | win.FILE_READ_ATTRIBUTES, win.SHARE_ALL)
    try:
        win.verify_protected(handle, directory=True)
    finally:
        win._close(handle)
    folder.handle = win._open(target, win.READ_CONTROL | win.FILE_READ_ATTRIBUTES, win.SHARE_RW)
    try:
        for name in ("bridge.toml", "chat.toml"):
            assert folder.read_back(name, 4096)
        folder._check_child(target / "data", directory=True)
        folder._check_child(target / "skills", directory=True)
    finally:
        folder.close()


@win_only
def test_second_run_never_reuses_or_overwrites(capsysbinary, parent, ports):
    target = parent / "app"
    _, out = run(capsysbinary, argv(target, *ports))
    approve = approve_code(out)
    assert run(capsysbinary, argv(target, *ports, approve=approve))[0] == 0
    before = {n: (target / n).read_bytes() for n in ("bridge.toml", "chat.toml")}
    code, out = run(capsysbinary, argv(target, *ports, approve=approve))
    assert code == 1 and "code=exists" in out
    assert {n: (target / n).read_bytes() for n in before} == before


@win_only
def test_existing_empty_folder_file_and_link_targets_are_refused(capsysbinary, parent, ports):
    for kind in ("dir", "file", "link"):
        target = parent / kind
        if kind == "dir":
            target.mkdir()
        elif kind == "file":
            target.write_bytes(b"x")
        else:
            real = parent / "real"
            real.mkdir(exist_ok=True)
            try:
                os.symlink(real, target, target_is_directory=True)
            except OSError:
                continue  # no symlink right on this machine
        code, out = run(capsysbinary, argv(target, *ports))
        assert code == 1 and "code=exists" in out, kind
    assert list((parent / "dir").iterdir()) == []


@win_only
def test_junction_parent_and_junction_in_chain_are_refused(capsysbinary, parent, ports):
    real = parent / "real"
    real.mkdir()
    junction = parent / "junction"
    made = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(real)], capture_output=True, check=False
    )
    if made.returncode != 0:
        pytest.skip("no junction on this machine")
    for target in (junction / "app", junction / "deeper" / "app"):
        code, out = run(capsysbinary, argv(target, *ports))
        assert code == 1 and "code=parent-invalid" in out
    assert listing(real) == []


@win_only
@pytest.mark.parametrize(
    "raw",
    [
        "relative\\app",
        "app",
        "\\\\server\\share\\app",
        "\\\\?\\C:\\x\\app",
        "\\\\.\\C:\\x\\app",
        "C:app",
        "C:\\x\\..\\app",
        "C:\\x\\app:stream",
        "C:\\x\\app.",
        "C:\\x\\app ",
        "C:\\x\\con",
        "C:\\x\\a|b",
        "C:\\",
        "C:\\app",
        "~\\app",
        "",
        "Z:\\no\\such\\drive\\app",
    ],
)
def test_bad_target_paths_stop_before_anything_is_touched(capsysbinary, ports, raw):
    code, out = run(capsysbinary, argv(raw, *ports) if raw else ["init", "--dir", "", "--origin", ORIGIN])
    assert code in (1,) and "code=" in out
    assert raw not in out or raw == ""


@win_only
def test_missing_parent_is_refused(capsysbinary, parent, ports):
    code, out = run(capsysbinary, argv(parent / "no" / "app", *ports))
    assert code == 1 and "code=parent-invalid" in out and not (parent / "no").exists()


@win_only
def test_parent_swapped_after_preview_invalidates_the_approval(capsysbinary, parent, ports):
    target = parent / "app"
    _, out = run(capsysbinary, argv(target, *ports))
    approve = approve_code(out)
    parent.rename(parent.with_name("base-old"))
    parent.mkdir()
    code, out = run(capsysbinary, argv(target, *ports, approve=approve))
    assert code == 1 and "code=approval-mismatch" in out and listing(parent) == []


@win_only
def test_busy_equal_and_reserved_ports_are_refused(capsysbinary, parent, ports):
    target = parent / "app"
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        taken = busy.getsockname()[1]
        code, out = run(capsysbinary, argv(target, taken, ports[1]))
        assert code == 1 and "code=port-busy" in out
    code, out = run(capsysbinary, argv(target, ports[0], ports[0]))
    assert code == 1 and "code=port-invalid" in out
    code, out = run(capsysbinary, argv(target, 8765, ports[1]))
    assert code == 1 and "code=port-invalid" in out
    assert not target.exists()


@win_only
@pytest.mark.parametrize("missing", ["dir", "origin", "callback", "public-port", "admin-port"])
def test_missing_required_option_is_refused(capsysbinary, parent, ports, missing):
    code, out = run(capsysbinary, argv(parent / "app", *ports, **{missing: None}))
    assert code == 1 and "code=args-invalid" in out and listing(parent) == []


@win_only
@pytest.mark.parametrize("stage", ["marker", "first-file", "second-file", "cross-check", "remove-marker"])
def test_failure_after_creation_leaves_a_marked_incomplete_folder(
    capsysbinary, parent, ports, monkeypatch, stage
):
    from dot_bridge import paseo_setup_win as win

    target = parent / "app"
    _, out = run(capsysbinary, argv(target, *ports))
    approve = approve_code(out)
    real_write = win.PrivateDir.write_new
    seen = []

    def write(self, name, data):
        seen.append(name)
        boom = {
            "marker": name == setup.MARKER,
            "first-file": name == "bridge.toml",
            "second-file": name == "chat.toml",
        }
        if boom.get(stage):
            raise Fail("write-failed")
        return real_write(self, name, data)

    monkeypatch.setattr(win.PrivateDir, "write_new", write)
    if stage == "cross-check":
        monkeypatch.setattr(setup, "cross_check", lambda *a: (_ for _ in ()).throw(Fail("verify-failed")))
    if stage == "remove-marker":
        monkeypatch.setattr(
            win.PrivateDir, "remove_file", lambda self, name: (_ for _ in ()).throw(Fail("remove-failed"))
        )
    code, out = run(capsysbinary, argv(target, *ports, approve=approve))
    assert code == 3 and "incomplete=1" in out
    assert target.is_dir() and (target / setup.MARKER).exists() == (stage != "marker")
    assert str(target) not in out
    # The failed folder is never reused: a new run refuses it.
    monkeypatch.undo()
    code, out = run(capsysbinary, argv(target, *ports))
    assert code == 1 and "code=exists" in out


@win_only
def test_unexpected_exception_text_is_never_printed(capsysbinary, parent, ports, monkeypatch):
    target = parent / "app"
    _, out = run(capsysbinary, argv(target, *ports))
    approve = approve_code(out)
    monkeypatch.setattr(
        setup, "cross_check", lambda *a: (_ for _ in ()).throw(RuntimeError("SECRET-PATH-C:\\Users\\x"))
    )
    code, out = run(capsysbinary, argv(target, *ports, approve=approve))
    assert code == 3 and "SECRET" not in out and "Users" not in out and "code=internal-error" in out


@win_only
def test_other_files_in_the_parent_are_untouched(capsysbinary, parent, ports):
    sibling = parent / "keep.txt"
    sibling.write_bytes(b"mine")
    other = parent / "other"
    other.mkdir()
    (other / "a.toml").write_bytes(b"x = 1")
    target = parent / "app"
    _, out = run(capsysbinary, argv(target, *ports))
    assert run(capsysbinary, argv(target, *ports, approve=approve_code(out)))[0] == 0
    assert sibling.read_bytes() == b"mine" and (other / "a.toml").read_bytes() == b"x = 1"
    assert listing(parent) == ["app", "keep.txt", "other"]


def test_help_is_fixed_text_in_both_languages(capsysbinary):
    for lang in ("ko", "en"):
        assert setup.run(["--help", "--lang", lang]) == 0
        assert capsysbinary.readouterr().out.decode("utf8").strip() == texts.TEXT[lang]["help"]


def test_bad_arguments_never_echo_their_values(capsysbinary):
    code = setup.run(["init", "--bogus-SECRETVALUE", "C:\\SECRET\\path", "--lang", "en"])
    out = capsysbinary.readouterr().out.decode("utf8")
    assert code == 1 and "SECRET" not in out and not KOREAN.search(out)


@pytest.mark.skipif(IS_WINDOWS, reason="non-Windows refusal")
def test_other_systems_stop_cleanly(capsysbinary, tmp_path):
    code, out = run(capsysbinary, argv(tmp_path / "app"))
    assert code == 1 and "code=windows-only" in out


def test_module_runs_as_a_script_with_help(tmp_path):
    root = Path(__file__).resolve().parents[1] / "src"
    code = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_setup', run_name='__main__')
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-c", code, str(root), "--help", "--lang", "en"],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0 and proc.stderr == b""
    assert proc.stdout.decode("utf8").strip() == texts.TEXT["en"]["help"]
