"""Configuration schema and TOML loader for dot-bridge."""

from __future__ import annotations

import os
import re
import secrets
import tomllib
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _is_valid_dotmail(address: str) -> bool:
    if not isinstance(address, str) or address.count("@") != 1:
        return False
    local, domain = address.strip().split("@", 1)
    domain_l = domain.lower()
    return bool(local) and (domain_l == "dotmail.com" or domain_l.endswith(".dotmail.com"))


# Optional key for the narrow chat endpoints only (never the admin api_key).
CHAT_KEY_RE = re.compile(r"[A-Za-z0-9_-]{32,128}", re.ASCII)


def _default_paseo_cli() -> str:
    local = Path(os.environ.get("LOCALAPPDATA", ""))
    if not local.is_absolute():
        try:
            local = Path.home() / "AppData" / "Local"
        except RuntimeError:
            return ""
    if not local.is_absolute():
        return ""
    return str(local / "Programs" / "Paseo" / "resources" / "bin" / "paseo.cmd")


DEFAULT_PASEO_CLI = _default_paseo_cli()


class NotifySettings(BaseModel):
    """Optional Paseo CLI notification configuration for batch completion."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    paseo_cli: str = DEFAULT_PASEO_CLI
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)

    @model_validator(mode="after")
    def require_launcher(self) -> NotifySettings:
        if self.enabled and not self.paseo_cli:
            raise ValueError("Set notify.paseo_cli explicitly when no user directory is available")
        return self

    @field_validator("paseo_cli", mode="before")
    @classmethod
    def default_if_empty(cls, value: Any) -> str:
        if value is None:
            return DEFAULT_PASEO_CLI
        if isinstance(value, str):
            stripped = value.strip()
            return stripped or DEFAULT_PASEO_CLI
        return value


class FeatureSettings(BaseModel):
    """Independent production opt-ins; existing configurations keep legacy behavior."""

    model_config = ConfigDict(extra="forbid")

    persistent_mode: bool = False
    progress_renews_lease: bool = False
    checkpoint_resume: bool = False
    chunked_read: bool = False
    claim_replay: bool = False
    late_submit_grace_seconds: int = Field(default=0, ge=0, le=900)


class IdleRadarSettings(BaseModel):
    """Local worker only; never implied by pilot or Persistent defaults."""

    model_config = ConfigDict(extra="forbid")
    enabled: bool = Field(default=False, strict=True)


class PilotSettings(BaseModel):
    """Opt-in pilot behaviors. Every flag is inert unless ``enabled = true``.

    Keep these in a *separate* bridge.toml (own db_path, ports, storage_key, and
    Cloud Dot subscription) so the production queue never sees pilot behavior.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    # Ask Cloud Dot to run batches in Persistent mode unless a batch says otherwise.
    persistent_default: bool = True
    # A progress report also extends the lease (never past the absolute deadline).
    progress_renews_lease: bool = True
    # Hard per-attempt ceiling that heartbeats/progress can never extend past.
    absolute_deadline_seconds: int = Field(default=4 * 3600, ge=60, le=24 * 3600)
    # Re-claimed tasks carry the previous attempt's latest progress note.
    checkpoint_resume: bool = True
    # A just-expired, not-yet-reclaimed claim token may still submit for this long.
    late_submit_grace_seconds: int = Field(default=120, ge=0, le=900)


def pilot_features(pilot: PilotSettings) -> FeatureSettings:
    return FeatureSettings(
        persistent_mode=True,
        progress_renews_lease=pilot.progress_renews_lease,
        checkpoint_resume=pilot.checkpoint_resume,
        chunked_read=True,
        claim_replay=True,
        late_submit_grace_seconds=pilot.late_submit_grace_seconds,
    )


class SmtpSettings(BaseModel):
    """Optional SMTP configuration for Dotmail fallback notifications.

    The SMTP password is never stored in bridge.toml; read it from the env var
    named by ``password_env`` (default: ``DOT_BRIDGE_SMTP_PASSWORD``).
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    host: str = ""
    port: int = Field(default=587, ge=1, le=65535)
    security: Literal["starttls", "ssl"] = "starttls"
    username: str = ""
    password_env: str = "DOT_BRIDGE_SMTP_PASSWORD"
    from_address: str = ""
    to_dotmail: str = ""
    channel_to_dotmail: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_enabled_fields(self) -> SmtpSettings:
        for ch, addr in self.channel_to_dotmail.items():
            if not ch or not _is_valid_dotmail(addr):
                raise ValueError(
                    f"channel_to_dotmail[{ch!r}] must be a @dotmail.com or @*.dotmail.com address"
                )
        if not self.enabled:
            return self
        if not self.host or not self.from_address or not self.to_dotmail:
            raise ValueError("SMTP enabled=true requires host, from_address, and default to_dotmail")
        if not _is_valid_dotmail(self.to_dotmail):
            raise ValueError("to_dotmail must be a @dotmail.com or @*.dotmail.com address")
        return self

    def recipient_for_channel(self, channel: str) -> str:
        return self.channel_to_dotmail.get(channel) or self.to_dotmail

    def resolve_password(self) -> str:
        return os.environ.get(self.password_env, "")


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_base_url: str
    redirect_uri: str | None = None
    redirect_uris: list[str] = Field(default_factory=list)
    client_id: str = "dot-bridge"
    owner_user_id: str = "owner"
    owner_key: str = Field(min_length=32)
    api_key: str = Field(min_length=32)
    storage_key: str
    # None = the chat routes are not registered at all.
    chat_key: str | None = None
    host: str = "127.0.0.1"
    public_port: int = Field(default=8765, ge=1, le=65535)
    admin_port: int = Field(default=8766, ge=1, le=65535)
    db_path: Path = Path("data/bridge.sqlite3")
    skills_dir: Path = Path("skills")
    readonly_roots: dict[str, Path] = Field(default_factory=dict)
    # A separate opt-in: ordinary read-only roots do not enable coding from Paseo.
    paseo_coding_roots: list[str] = Field(default_factory=list)
    # Separate opt-in for direct work from Paseo: alias -> exact git top-level.
    # Ignored (mode off) while any [readonly_roots] entry exists.
    paseo_agent_roots: dict[str, Path] = Field(default_factory=dict)
    allow_untracked_roots: list[str] = Field(default_factory=list)
    state_snapshot_path: Path | None = None
    max_active_tasks: int = Field(default=6, ge=1, le=30)
    default_lease_seconds: int = Field(default=900, ge=30, le=7200)
    fallback_delay_seconds: int = Field(default=120, ge=5, le=3600)
    smtp_cooldown_seconds: int = Field(default=60, ge=5, le=3600)
    smtp: SmtpSettings = Field(default_factory=SmtpSettings)
    notify: NotifySettings = Field(default_factory=NotifySettings)
    pilot: PilotSettings = Field(default_factory=PilotSettings)
    features: FeatureSettings = Field(default_factory=FeatureSettings)
    idle_radar: IdleRadarSettings = Field(default_factory=IdleRadarSettings)
    config_path: Path | None = Field(default=None, exclude=True)

    @property
    def effective_features(self) -> FeatureSettings:
        return pilot_features(self.pilot) if self.pilot.enabled else self.features

    @field_validator("public_base_url")
    @classmethod
    def public_origin(cls, value: str) -> str:
        parsed = urlsplit(value)
        local_http = parsed.scheme == "http" and parsed.hostname in (
            "127.0.0.1",
            "localhost",
            "::1",
        )
        if (
            not parsed.hostname
            or (parsed.scheme != "https" and not local_http)
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise ValueError("public_base_url must be an origin like https://example.com")
        return value.rstrip("/")

    @field_validator("redirect_uri", mode="before")
    @classmethod
    def empty_redirect(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("redirect_uris", mode="before")
    @classmethod
    def clean_redirect_uris(cls, value):
        if value is None:
            return []
        if isinstance(value, list):
            return [v.strip() for v in value if isinstance(v, str) and v.strip()]
        return value

    @property
    def all_redirect_uris(self) -> list[str]:
        merged: list[str] = []
        if self.redirect_uri:
            merged.append(self.redirect_uri)
        for uri in self.redirect_uris:
            if uri not in merged:
                merged.append(uri)
        return merged

    @field_validator("state_snapshot_path", mode="before")
    @classmethod
    def empty_snapshot(cls, value):
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("storage_key")
    @classmethod
    def valid_storage_key(cls, value: str) -> str:
        Fernet(value.encode("ascii"))
        return value

    @field_validator("chat_key")
    @classmethod
    def valid_chat_key(cls, value: str | None) -> str | None:
        if value is not None and not CHAT_KEY_RE.fullmatch(value):
            raise ValueError("chat_key must be 32-128 ASCII URL-safe characters")
        return value

    @field_validator("host")
    @classmethod
    def loopback_only_host(cls, value: str) -> str:
        if value not in ("127.0.0.1", "localhost", "::1"):
            raise ValueError("host must be loopback (127.0.0.1, localhost, or ::1)")
        return value

    @model_validator(mode="after")
    def validate_cross_fields(self) -> Settings:
        if self.public_port == self.admin_port:
            raise ValueError("public_port and admin_port must be distinct for port isolation")
        if len({self.owner_key, self.api_key, self.storage_key}) < 3:
            raise ValueError("owner_key, api_key, and storage_key must be distinct")
        if self.chat_key is not None and self.chat_key in (
            self.owner_key,
            self.api_key,
            self.storage_key,
        ):
            raise ValueError("chat_key must differ from every other key")
        return self

    @classmethod
    def from_file(cls, path: str | Path = "bridge.toml", *, diagnose: bool = False) -> Settings:
        config_path = Path(path).resolve()
        raw = tomllib.loads(config_path.read_text(encoding="utf-8-sig"))
        base_dir = config_path.parent

        def resolve_rel(p: str | Path) -> Path:
            candidate = Path(p)
            return candidate if candidate.is_absolute() else (base_dir / candidate)

        if "db_path" in raw:
            raw["db_path"] = resolve_rel(raw["db_path"])
        if "skills_dir" in raw:
            raw["skills_dir"] = resolve_rel(raw["skills_dir"])
        if raw.get("state_snapshot_path"):
            raw["state_snapshot_path"] = resolve_rel(raw["state_snapshot_path"])
        if isinstance(raw.get("readonly_roots"), dict):
            raw["readonly_roots"] = {
                k: resolve_rel(v) for k, v in raw["readonly_roots"].items()
            }
        if isinstance(raw.get("paseo_agent_roots"), dict):
            raw["paseo_agent_roots"] = {
                k: resolve_rel(v) for k, v in raw["paseo_agent_roots"].items()
            }
        if "config_path" in raw:
            raise ValueError("config_path cannot be configured inside bridge.toml")
        cfg = cls.model_validate(raw)
        cfg.config_path = config_path
        if not diagnose:
            require_pilot_isolation(cfg)
        return cfg


ACP_MINIMAL_KEYS = frozenset(("host", "admin_port", "chat_key"))


def read_acp_minimal(path: str | Path) -> tuple[str, int, str] | None:
    """Strict read of the ACP-only file: exactly host, admin_port and chat_key.

    Returns None when the file is not that shape (or unreadable), so the caller
    falls back to the full settings. Once the three-key shape is present, any
    invalid value raises: a chat key never degrades into another mode.
    """
    try:
        raw = tomllib.loads(Path(path).read_text(encoding="utf-8-sig"))
    except OSError:
        return None
    if set(raw) != ACP_MINIMAL_KEYS:
        return None
    host, port, key = raw["host"], raw["admin_port"], raw["chat_key"]
    if (
        host != "127.0.0.1"
        or type(port) is not int
        or not 1 <= port <= 65535
        or type(key) is not str
        or not CHAT_KEY_RE.fullmatch(key)
    ):
        raise ValueError("invalid ACP chat configuration")
    return host, port, key


PRODUCTION_PORTS = (8765, 8766)
PILOT_PORTS = (18765, 18766)
PILOT_DB = Path("data-pilot/bridge.sqlite3")


def pilot_isolation_issues(settings: Settings) -> list[str]:
    if not settings.pilot.enabled:
        if settings.config_path and settings.config_path.name.lower() == "bridge.pilot.toml":
            return ["pilot: bridge.pilot.toml requires [pilot] enabled = true."]
        if any(p.lower() == "data-pilot" for p in settings.db_path.resolve().parts):
            return ["pilot: data-pilot is reserved for an enabled pilot config."]
        return []
    issues: list[str] = []
    if settings.idle_radar.enabled:
        issues.append("pilot: disable idle_radar; it is for the PC bridge only.")
    if {settings.public_port, settings.admin_port}.intersection(PRODUCTION_PORTS):
        issues.append("pilot: public_port/admin_port must avoid both 8765 and 8766.")
    base = settings.config_path.parent if settings.config_path else Path.cwd().resolve()
    if settings.config_path and settings.config_path.name.lower() == "bridge.toml":
        issues.append("pilot: use a separate config such as bridge.pilot.toml.")
    db = base / PILOT_DB
    if (settings.db_path.resolve() != db or db.is_symlink() or db.parent.is_symlink()
            or (db.exists() and db.stat().st_nlink > 1)):
        issues.append("pilot: db_path must be a dedicated data-pilot/bridge.sqlite3 (no links).")
    snapshot = settings.state_snapshot_path
    if snapshot and snapshot.resolve() != db.with_name("state.json"):
        issues.append("pilot: disable state_snapshot_path or use data-pilot/state.json.")
    if settings.notify.enabled or settings.smtp.enabled:
        issues.append("pilot: disable notify and smtp; use a separate MCP subscription.")
    return issues


class PilotIsolationError(ValueError):
    """Pilot configuration would overlap production resources."""


def require_pilot_isolation(settings: Settings) -> None:
    if issues := pilot_isolation_issues(settings):
        raise PilotIsolationError(" ".join(issues))


def _toml_quote(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def write_config(
    path: str | Path,
    public_base_url: str,
    *,
    public_port: int | None = None,
    admin_port: int | None = None,
    pilot: bool = False,
) -> Path:
    """Create a fresh bridge.toml with random keys; never overwrites existing files."""
    target = Path(path)
    owner_key = secrets.token_urlsafe(32)
    api_key = secrets.token_urlsafe(32)
    storage_key = Fernet.generate_key().decode("ascii")
    ports = PILOT_PORTS if pilot else PRODUCTION_PORTS
    public_port = ports[0] if public_port is None else public_port
    admin_port = ports[1] if admin_port is None else admin_port
    db = PILOT_DB if pilot else Path("data/bridge.sqlite3")
    base = target.resolve().parent
    cfg = Settings(
        config_path=target.resolve(),
        db_path=base / db,
        notify=NotifySettings(enabled=not pilot),
        pilot=PilotSettings(enabled=pilot),
        public_base_url=public_base_url,
        owner_key=owner_key,
        api_key=api_key,
        storage_key=storage_key,
        public_port=public_port,
        admin_port=admin_port,
    )
    require_pilot_isolation(cfg)
    lines = [
        f"public_base_url = {_toml_quote(public_base_url.rstrip('/'))}",
        "# Set redirect_uri to the exact callback URL shown in ChatGPT plugin registration.",
        'redirect_uri = ""',
        'client_id = "dot-bridge"',
        'owner_user_id = "owner"',
        f"owner_key = {_toml_quote(owner_key)}",
        f"api_key = {_toml_quote(api_key)}",
        f"storage_key = {_toml_quote(storage_key)}",
        'host = "127.0.0.1"',
        f"public_port = {public_port}",
        f"admin_port = {admin_port}",
        f'db_path = "{db.as_posix()}"',
        'skills_dir = "skills"',
        "# Optional best-effort read-only state dump (leave empty to disable):",
        'state_snapshot_path = ""',
        "max_active_tasks = 6",
        "default_lease_seconds = 900",
        "fallback_delay_seconds = 120",
        "smtp_cooldown_seconds = 60",
        "",
        "[readonly_roots]",
        '# Add explicitly approved public reference directories only, e.g.:',
        '# public-docs = "C:/Example/PublicDocs"',
        "",
        "[smtp]",
        "enabled = false",
        'host = ""',
        "port = 587",
        'security = "starttls"',
        'username = ""',
        'password_env = "DOT_BRIDGE_SMTP_PASSWORD"',
        'from_address = ""',
        'to_dotmail = ""',
        "",
        "[notify]",
        "enabled = false" if pilot else "enabled = true",
        f"paseo_cli = {_toml_quote(DEFAULT_PASEO_CLI)}",
        "",
    ]
    if pilot:
        lines.append("[pilot]")
        lines.extend(f"{k} = {str(v).lower()}" for k, v in cfg.pilot.model_dump().items())
        lines.append("")
    content = "\n".join(lines).encode("utf-8")
    fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    return target
