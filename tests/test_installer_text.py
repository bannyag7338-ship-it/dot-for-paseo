"""The installer scripts and the connection guide must carry the same Dot instructions."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
# Public tree: scripts at the root and guides in docs/. Private tree: everything under public/.
ROOT = REPO if (REPO / "install.ps1").is_file() else REPO / "public"
DOCS = REPO / "docs" if (REPO / "install.ps1").is_file() else REPO / "public" / "docs"
INSTALL = ROOT / "install.ps1"
UNINSTALL = ROOT / "uninstall.ps1"
pytestmark = pytest.mark.skipif(not INSTALL.is_file(), reason="installer scripts not found")


def doc_block(path: Path) -> str:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    start = text.index("\n## 4.")
    begin = text.index("```text\n", start) + len("```text\n")
    return text[begin : text.index("\n```", begin)]


def script_block(name: str) -> str:
    text = INSTALL.read_text(encoding="utf-8-sig").replace("\r\n", "\n")
    match = re.search(rf"\${name} = @'\n(.*?)\n'@", text, re.S)
    assert match, name
    return match.group(1)


def test_instruction_text_matches_the_guides():
    assert script_block("InstructionsKo") == doc_block(DOCS / "CONNECT.ko.md")
    assert script_block("InstructionsEn") == doc_block(DOCS / "CONNECT.md")


@pytest.mark.parametrize("path", [INSTALL, UNINSTALL])
def test_scripts_start_with_a_bom_so_windows_powershell_reads_korean(path):
    assert path.read_bytes().startswith(b"\xef\xbb\xbf")


def test_installer_never_prints_secrets_or_runs_elevated():
    text = INSTALL.read_text(encoding="utf-8-sig")
    assert "IsInRole" in text and "Administrator" in text
    for forbidden in ("Write-Host $ownerKey", "Say $ownerKey", "Write-Output $ownerKey", "Invoke-Expression", "Invoke-WebRequest"):
        assert forbidden not in text
    assert "SHA256" in text and "Set-Clipboard" in text


def test_scripts_use_only_the_fixed_install_folder_and_no_middle_dot():
    for path in (INSTALL, UNINSTALL):
        text = path.read_text(encoding="utf-8-sig")
        assert "DotForPaseo" in text
        assert not any(ch in text for ch in "·•∙・")


def test_installer_guards_found_in_review():
    text = INSTALL.read_text(encoding="utf-8-sig")
    # Test hooks only in an explicit test mode under the temp folder.
    assert "DOT_TEST_MODE" in text and "function Hook" in text
    for name in ("DOT_ASSUME_YES", "DOT_TASK_SUFFIX", "DOT_ORIGIN", "DOT_SKIP_PLUGIN"):
        assert f"$env:{name}" not in text, name
    # Clipboard keeps the owner key out of history and cloud sync.
    for fmt in ("CanIncludeInClipboardHistory", "CanUploadToCloudClipboard", "ExcludeClipboardContentFromMonitorProcessing"):
        assert fmt in text
    # Any Python 3.11 or later, a half-made settings folder is detected, per-user task name, real log file.
    assert "py -0p" in text and "311" in text
    assert "INCOMPLETE.txt" in text and "Test-ConfigComplete" in text
    assert "$env:USERNAME" in text and "-EncodedCommand" in text and "bridge.log" in text
    assert "*> $null" not in text
    # Rerun updates dependencies and reloads the plugin.
    assert "'--upgrade'" in text and "'reload'" in text
    # A printed start command must run when pasted into PowerShell.
    assert "'  & \"' + $bridge + '\" serve" in text


def test_guides_do_not_use_a_bare_dot_bridge_for_installer_users():
    for name in ("CONNECT.ko.md", "CONNECT.md"):
        text = (DOCS / name).read_text(encoding="utf-8")
        assert "dot-bridge doctor --config <" not in text and "dot-bridge status --config <" not in text
        assert "DotForPaseo" in text and "dot-bridge.exe" in text


def test_plugin_failure_shows_paseo_error_and_does_not_stop_the_installer():
    text = INSTALL.read_text(encoding="utf-8-sig")
    assert "throw 'plugin-install'" not in text and "throw 'plugin-reload'" not in text
    assert "pluginfail" in text and "Enable plugins" in text
    # The bridge wait is long enough for a slow first start.
    assert "$i -lt 120" in text


def test_guides_cover_reverting_a_wrong_address_for_installer_users():
    for name in ("CONNECT.ko.md", "CONNECT.md"):
        text = (DOCS / name).read_text(encoding="utf-8")
        assert "uninstall.ps1" in text and "`y`" in text
    for name in ("README.ko.md", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "28765" in text and "uninstall.ps1" in text


def test_readme_lists_exactly_the_dispatcher_tools_the_cli_provides():
    import asyncio

    from dot_bridge import public_cli

    class FakeSettings:
        host, admin_port, api_key = "127.0.0.1", 18766, "k"

    names = {t.name for t in asyncio.run(public_cli.create_dispatcher_mcp(FakeSettings()).list_tools())}
    for name in ("README.ko.md", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert all(f"`{tool}`" in text for tool in names)
        assert "mcp-stdio" in text and "claude mcp add dot-bridge --" in text


def test_guides_describe_direct_send_and_the_confirm_switch():
    for name in ("README.ko.md", "README.md"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert "`confirm`" in text
    for name in ("CONNECT.ko.md", "CONNECT.md"):
        text = (DOCS / name).read_text(encoding="utf-8")
        assert "`confirm`" in text
        assert "bat_" in text
    for name in ("README.ko.md", "README.md"):
        assert "매번 전송을 고르는 방식" not in (ROOT / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("suffix", [".ko.md", ".md"])
def test_coding_guide_matches_installer_and_cli(suffix):
    guide = (DOCS / ("CODING" + suffix)).read_text(encoding="utf-8")
    title = "[Dot for Paseo 코딩 승인 v1]"
    assert guide.count("```text\n" + title) == 1
    installer = INSTALL.read_text(encoding="utf-8-sig")
    pattern = re.search(r"\$block = \[regex\]::Match\(\$doc, '([^']+)'\)", installer)
    assert pattern and "CODING" + suffix in installer
    copied = re.search(pattern.group(1), guide)
    assert copied and copied.group(1) == guide[guide.index(title):].split("\n```", 1)[0]
    assert "CODING" + suffix in (ROOT / ("README" + suffix)).read_text(encoding="utf-8")
    assert "CODING" + suffix in (DOCS / ("CONNECT" + suffix)).read_text(encoding="utf-8")
    for name in ("root-entry", "pack", "enqueue", "wait", "collect", "verify"):
        assert "& $dot " + name + " " in guide
    assert "paseo_coding_roots" in guide and "/code app:" in guide
