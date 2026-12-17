"""Public ACP chat-only option and its link to the setup output.

Offline and synthetic. Child processes run ``python -I`` with this checkout on
the path; they read a synthetic config, write nothing, and make no request
(stdin is closed right after start, so no turn is ever sent).
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet

from dot_bridge import paseo_acp as acp
from dot_bridge import paseo_acp_text as text
from dot_bridge import paseo_setup as setup

ROOT = Path(__file__).resolve().parents[1] / "src"
CHAT = "c" * 43
RUNNER = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
runpy.run_module('dot_bridge.paseo_acp', run_name='__main__')
"""


def chat_file(tmp_path, name="chat.toml", key=CHAT, port=19123):
    path = tmp_path / name
    path.write_text(f'host = "127.0.0.1"\nadmin_port = {port}\nchat_key = "{key}"\n', encoding="utf8")
    return path


def full_file(tmp_path, with_chat_key=False):
    path = tmp_path / "full.toml"
    body = (
        'public_base_url="https://example.org"\nadmin_port=19123\n'
        f'owner_key="{"o" * 32}"\napi_key="{"a" * 32}"\nstorage_key="{Fernet.generate_key().decode()}"\n'
    )
    if with_chat_key:
        body += f'chat_key="{CHAT}"\n'
    path.write_text(body, encoding="utf8")
    return path


def start(args, stdin=b""):
    return subprocess.run(
        [sys.executable, "-I", "-c", RUNNER, str(ROOT), *args],
        input=stdin,
        capture_output=True,
        timeout=20,
        check=False,
    )


@pytest.mark.parametrize(
    "argv,expected",
    [
        (["--config", "C:/x.toml"], (Path("C:/x.toml"), "ko", True, False)),
        (["--config", "C:/x.toml", "--chat-only"], (Path("C:/x.toml"), "ko", True, True)),
        (["--chat-only", "--lang", "en", "--config", "C:/x.toml"], (Path("C:/x.toml"), "en", True, True)),
        (["--ch", "--config", "C:/x.toml"], (Path("C:/x.toml"), "ko", True, True)),
        (["--chat-only=1", "--config", "C:/x.toml"], (None, "ko", False, False)),
        (["--chat-onl"], (None, "ko", True, True)),
        (["--chat-onlyx"], (None, "ko", False, False)),
        (["--c", "C:/x.toml"], (Path("C:/x.toml"), "ko", True, False)),
        (["--co", "C:/x.toml"], (Path("C:/x.toml"), "ko", True, False)),
        (["--config=C:/x.toml", "--chat-only", "stray"], (Path("C:/x.toml"), "ko", False, True)),
    ],
)
def test_resolve_all_reads_the_flag_without_a_value(argv, expected):
    assert acp.resolve_all(argv) == expected


def test_resolve_keeps_its_original_three_value_contract():
    assert acp.resolve(["--config", "C:/x.toml", "--lang", "en", "--chat-only"]) == (
        Path("C:/x.toml"),
        "en",
        True,
    )
    assert acp.resolve(["--lang", "fr"]) == (None, "ko", False)


@pytest.mark.parametrize("lang", text.LANGS)
def test_help_names_the_chat_only_option_in_both_languages(lang):
    proc = start(["--lang", lang, "--help"])
    out = proc.stdout.decode("utf8")
    assert proc.returncode == 0 and out.strip() == text.TEXT[lang]["help"]
    assert "[--chat-only]" in out
    for item in ("host", "admin_port", "chat_key"):
        assert item in out
    assert "·" not in out


def test_old_command_still_starts_with_a_full_admin_config(tmp_path):
    proc = start(["--config", str(full_file(tmp_path))])
    assert proc.returncode == 0 and proc.stderr == b""


def test_old_command_still_starts_with_a_chat_key_in_a_full_config(tmp_path):
    proc = start(["--config", str(full_file(tmp_path, with_chat_key=True))])
    assert proc.returncode == 0 and proc.stderr == b""


@pytest.mark.parametrize("lang", text.LANGS)
def test_chat_only_starts_with_the_three_key_file(tmp_path, lang):
    proc = start(["--config", str(chat_file(tmp_path)), "--lang", lang, "--chat-only"])
    assert proc.returncode == 0 and proc.stderr == b"" and proc.stdout == b""


@pytest.mark.parametrize("lang", text.LANGS)
def test_chat_only_refuses_a_full_config_even_with_a_chat_key(tmp_path, lang):
    for cfg in (full_file(tmp_path), full_file(tmp_path, with_chat_key=True)):
        proc = start(["--config", str(cfg), "--lang", lang, "--chat-only"])
        assert proc.returncode == 1 and proc.stdout == b""
        assert proc.stderr.decode("utf8").strip() == text.TEXT[lang]["startup_failed"]
        assert "a" * 32 not in proc.stderr.decode("utf8") and str(tmp_path) not in proc.stderr.decode("utf8")


@pytest.mark.parametrize(
    "body",
    [
        'host = "127.0.0.1"\nadmin_port = 19123\n',
        f'host = "127.0.0.1"\nadmin_port = 19123\nchat_key = "{CHAT}"\napi_key = "{"a" * 32}"\n',
        f'host = "localhost"\nadmin_port = 19123\nchat_key = "{CHAT}"\n',
        'host = "127.0.0.1"\nadmin_port = 19123\nchat_key = "short"\n',
        f'host = "127.0.0.1"\nadmin_port = "19123"\nchat_key = "{CHAT}"\n',
        "not toml at all [[[",
        "",
    ],
)
def test_chat_only_refuses_every_other_shape(tmp_path, body):
    cfg = tmp_path / "x.toml"
    cfg.write_text(body, encoding="utf8")
    proc = start(["--config", str(cfg), "--chat-only"])
    assert proc.returncode == 1 and proc.stdout == b""
    assert proc.stderr.decode("utf8").strip() == text.TEXT["ko"]["startup_failed"]


def test_chat_only_refuses_a_missing_file_and_a_relative_path(tmp_path):
    for target in (str(tmp_path / "missing.toml"), "chat.toml"):
        proc = start(["--config", target, "--chat-only"])
        assert proc.returncode == 1 and proc.stderr.decode("utf8").strip() == text.TEXT["ko"]["startup_failed"]


def test_chat_only_never_reaches_the_admin_key_path(tmp_path, monkeypatch):
    called = []
    monkeypatch.setattr(acp.Settings, "from_file", classmethod(lambda cls, *a, **k: called.append(a)))
    monkeypatch.setattr(sys, "argv", ["x", "--config", str(full_file(tmp_path)), "--chat-only"])
    import asyncio

    with pytest.raises(ValueError):
        asyncio.run(acp.main())
    assert called == []


@pytest.mark.skipif(os.name != "nt", reason="Win32 시험은 Windows 전용")
def test_setup_output_is_exactly_what_public_acp_accepts(tmp_path):
    ports = (31411, 31412)
    parent = tmp_path / "base"
    parent.mkdir()
    target = parent / "app"
    args = [
        "init", "--dir", str(target), "--origin", "https://bridge.example.com",
        "--callback", "https://chatgpt.com/connector/oauth/cb123",
        "--public-port", str(ports[0]), "--admin-port", str(ports[1]),
    ]
    import io

    def run(extra):
        buffer = io.BytesIO()

        class Out:
            pass

        Out.buffer = buffer
        old = sys.stdout
        sys.stdout = Out
        try:
            setup.run(args + extra)
        finally:
            sys.stdout = old
        return buffer.getvalue().decode("utf8")

    code = re.search(r"approve=([0-9a-f]{16})", run([])).group(1)
    assert "code=ready" in run(["--approve", code])
    proc = start(["--config", str(target / "chat.toml"), "--lang", "ko", "--chat-only"])
    assert proc.returncode == 0 and proc.stderr == b""
    proc = start(["--config", str(target / "bridge.toml"), "--chat-only"])
    assert proc.returncode == 1


@pytest.mark.parametrize("flag", ["-h", "--help"])
@pytest.mark.parametrize(
    "tail,lang",
    [
        (["--lang=en"], "en"),
        (["--lang", "en"], "en"),
        (["--lang=ko"], "ko"),
        (["--lang", "ko"], "ko"),
        ([], "ko"),
    ],
)
@pytest.mark.parametrize("help_first", [True, False])
def test_help_language_does_not_depend_on_the_order(flag, tail, lang, help_first):
    argv = [flag, *tail] if help_first else [*tail, flag]
    proc = start(argv)
    assert proc.returncode == 0 and proc.stderr == b""
    assert proc.stdout.decode("utf8").strip() == text.TEXT[lang]["help"]


@pytest.mark.parametrize("help_first", [True, False])
def test_help_never_echoes_bad_options_or_secrets(help_first):
    junk = ["--bogus-SECRETOPT", "C:/SECRET/path.toml", "--lang=fr", "--config", "relative-secret.toml"]
    argv = ["--help", "--lang", "en", *junk] if help_first else ["--lang", "en", *junk, "--help"]
    proc = start(argv)
    out = proc.stdout.decode("utf8")
    assert proc.returncode == 0 and proc.stderr == b""
    assert out.strip() == text.TEXT["en"]["help"]
    assert "SECRET" not in out and "secret" not in out


def test_startup_failure_stays_fixed_and_hides_the_raw_arguments(tmp_path):
    proc = start(["--lang", "en", "--bogus-SECRETOPT", "x", "--config", "relative-secret.toml"])
    err = proc.stderr.decode("utf8")
    assert proc.returncode == 1 and proc.stdout == b""
    assert err.strip() == text.TEXT["en"]["startup_failed"]
    assert "SECRET" not in err and "secret" not in err


def test_resolve_ignores_help_flags_only_for_the_help_branch():
    # General start keeps rejecting an unknown option, help flags included.
    assert acp.resolve(["--help", "--lang", "en"]) == (None, "ko", False)
    assert acp.resolve(["--lang", "en", "--help"]) == (None, "en", False)
