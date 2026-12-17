"""Fixes the fact that the ACP adapter never reads Paseo's MCP servers.

The Paseo plugin API has no switch to withhold MCP servers from a provider, so
the adapter itself must ignore ``mcpServers`` in ``session/new``.
"""

import io
import json
from pathlib import Path

import httpx

from dot_bridge import paseo_acp as acp

SENTINEL = "MCP-SENTINEL-7f3a"


def rpc(method, rid=None, **params):
    msg = {"jsonrpc": "2.0", "method": method, "params": params}
    if rid is not None:
        msg["id"] = rid
    return json.dumps(msg, ensure_ascii=False).encode() + b"\n"


def run(servers):
    out = io.BytesIO()
    http = httpx.AsyncClient()
    adapter = acp.Adapter(http, out)
    adapter.receive(rpc("initialize", 1, protocolVersion=1))
    adapter.receive(rpc("session/new", 2, cwd="C:/work", mcpServers=servers))
    return [json.loads(line) for line in out.getvalue().splitlines()], out.getvalue().decode()


def test_mcp_servers_never_reach_the_reply_or_session():
    servers = [
        {"name": SENTINEL, "command": SENTINEL, "args": [SENTINEL], "env": [{"name": SENTINEL, "value": SENTINEL}]},
        {"type": "http", "name": SENTINEL, "url": f"http://{SENTINEL}.invalid/mcp", "headers": []},
    ]
    messages, raw = run(servers)
    assert SENTINEL not in raw
    assert "error" not in messages[-1]
    assert messages[-1]["result"]["sessionId"]


def test_reply_is_the_same_with_or_without_mcp_servers():
    def shape(servers):
        messages, _ = run(servers)
        result = dict(messages[-1]["result"])
        result.pop("sessionId")
        return messages[0], result

    assert shape([]) == shape([{"name": SENTINEL, "command": SENTINEL, "args": [], "env": []}])


def test_adapter_source_does_not_mention_mcp_servers():
    source = Path(acp.__file__).read_text(encoding="utf8")
    assert "mcpServers" not in source
    assert "mcp_servers" not in source
