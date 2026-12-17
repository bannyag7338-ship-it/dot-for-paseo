from pathlib import Path

import pytest

from dot_bridge import config

CLI = Path("Programs/Paseo/resources/bin/paseo.cmd")


def test_local_install(monkeypatch, tmp_path):
    local = tmp_path / "Example User" / "AppData" / "Local"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    assert config._default_paseo_cli() == str(local / CLI)
    custom = str(tmp_path / "custom" / "paseo.cmd")
    assert config.NotifySettings(paseo_cli=custom).paseo_cli == custom
    assert config.NotifySettings(paseo_cli=" ").paseo_cli == config.DEFAULT_PASEO_CLI


@pytest.mark.parametrize("value", [None, "", ".", "relative", "C:relative"])
def test_no_cwd_or_path_fallback(monkeypatch, tmp_path, value):
    if value is None:
        monkeypatch.delenv("LOCALAPPDATA", raising=False)
    else:
        monkeypatch.setenv("LOCALAPPDATA", value)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert Path(config._default_paseo_cli()) == tmp_path / "AppData" / "Local" / CLI


@pytest.mark.parametrize("pilot", [False, True])
def test_generated_example_is_inert(tmp_path, pilot):
    path = config.write_config(tmp_path / "example.toml", "https://example.org", pilot=pilot)
    assert '# public-docs = "C:/Example/PublicDocs"' in path.read_text(encoding="utf-8").splitlines()
    cfg = config.Settings.from_file(path)
    assert cfg.readonly_roots == {}
    assert cfg.notify.paseo_cli == config.DEFAULT_PASEO_CLI
    assert Path(cfg.notify.paseo_cli).is_absolute()
    assert cfg.notify.enabled is not pilot
