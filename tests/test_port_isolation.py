"""Verify strict physical isolation between public (8765) and local admin (8766) ASGI apps."""

from __future__ import annotations

import secrets
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet

from dot_bridge.apps import create_admin_app, create_public_app
from dot_bridge.config import Settings
from dot_bridge.engine import DotBridgeEngine


def _make_settings(tmp_path: Path) -> Settings:
    skills = tmp_path / "skills"
    skills.mkdir()
    return Settings(
        public_base_url="https://dot.example.com",
        redirect_uri="https://chatgpt.com/connector_platform_oauth_redirect",
        owner_key=secrets.token_urlsafe(32),
        api_key=secrets.token_urlsafe(32),
        storage_key=Fernet.generate_key().decode("ascii"),
        db_path=tmp_path / "bridge.sqlite3",
        skills_dir=skills,
    )


async def test_public_app_blocks_admin_api_and_exposes_oauth_metadata(tmp_path: Path):
    settings = _make_settings(tmp_path)
    engine = DotBridgeEngine(settings)
    await engine.initialize()
    pub_app = create_public_app(settings, engine=engine, start_worker=False)

    transport = httpx.ASGITransport(app=pub_app)
    async with (
        pub_app.router.lifespan_context(pub_app),
        httpx.AsyncClient(transport=transport, base_url="https://dot.example.com") as client,
    ):
        # Health and OAuth discovery/revoke/consent exist on public app
        r_health = await client.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["role"] == "public-mcp"

        r_meta = await client.get("/.well-known/oauth-authorization-server")
        assert r_meta.status_code == 200
        meta = r_meta.json()
        assert "events:read" in meta["scopes_supported"]
        assert "tasks:work" in meta["scopes_supported"]
        assert meta["token_endpoint_auth_methods_supported"] == ["none"]

        # Admin routes MUST NOT exist on the tunnel-facing app (even with valid API key!)
        headers = {"Authorization": f"Bearer {settings.api_key}"}
        r_batches = await client.get("/api/batches", headers=headers)
        assert r_batches.status_code == 404

        r_create = await client.post(
            "/api/batches",
            headers=headers,
            json={"title": "blocked", "tasks": [{"title": "t", "prompt": "p"}]},
        )
        assert r_create.status_code == 404

        r_subs = await client.get("/api/subscriptions", headers=headers)
        assert r_subs.status_code == 404


async def test_admin_app_blocks_mcp_and_enforces_bearer_and_origin(tmp_path: Path):
    settings = _make_settings(tmp_path)
    engine = DotBridgeEngine(settings)
    await engine.initialize()
    adm_app = create_admin_app(settings, engine=engine)

    transport = httpx.ASGITransport(app=adm_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8766") as client:
        # Health works
        assert (await client.get("/health")).json()["role"] == "local-admin"

        # MCP and OAuth routes MUST NOT exist on admin app
        assert (await client.post("/mcp", json={})).status_code == 404
        assert (await client.get("/.well-known/oauth-authorization-server")).status_code == 404
        assert (await client.get("/consent")).status_code == 404

        # Missing/wrong auth -> 401
        assert (await client.get("/api/batches")).status_code == 401
        assert (
            await client.get("/api/batches", headers={"Authorization": "Bearer wrong"})
        ).status_code == 401

        # Cross-origin rejected -> 403
        r_origin = await client.get(
            "/api/batches",
            headers={
                "Authorization": f"Bearer {settings.api_key}",
                "Origin": "https://evil.example",
            },
        )
        assert r_origin.status_code == 403

        # Valid loopback call succeeds
        r_ok = await client.get(
            "/api/batches",
            headers={"Authorization": f"Bearer {settings.api_key}"},
        )
        assert r_ok.status_code == 200
        assert r_ok.json() == {"batches": []}


def test_settings_reject_same_ports_or_non_loopback(tmp_path: Path):
    with pytest.raises(ValueError, match="distinct"):
        Settings(
            public_base_url="https://dot.example.com",
            owner_key=secrets.token_urlsafe(32),
            api_key=secrets.token_urlsafe(32),
            storage_key=Fernet.generate_key().decode("ascii"),
            public_port=8765,
            admin_port=8765,
            db_path=tmp_path / "b.sqlite3",
        )
    with pytest.raises(ValueError, match="loopback"):
        Settings(
            public_base_url="https://dot.example.com",
            owner_key=secrets.token_urlsafe(32),
            api_key=secrets.token_urlsafe(32),
            storage_key=Fernet.generate_key().decode("ascii"),
            host="0.0.0.0",
            db_path=tmp_path / "b.sqlite3",
        )
