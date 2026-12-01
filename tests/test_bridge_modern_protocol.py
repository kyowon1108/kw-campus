"""claude.ai speaks the 2026-07-28 protocol (server/discover, subscriptions/listen). On Lambda a listen
stream never ends and holds the instance to its timeout, so neither MCP server offers it."""

import threading
import time

from mcp_types import (
    CLIENT_CAPABILITIES_META_KEY,
    CLIENT_INFO_META_KEY,
    PROTOCOL_VERSION_META_KEY,
)
from test_bridge import FakeDevice, env, oauth, register  # noqa: F401

from kwcampus import public_http

VERSION = "2026-07-28"
META = {PROTOCOL_VERSION_META_KEY: VERSION, CLIENT_CAPABILITIES_META_KEY: {}, CLIENT_INFO_META_KEY: {"name": "t", "version": "1"}}


def _headers(method: str, token: str | None = None) -> dict:
    h = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": VERSION, "Mcp-Method": method}
    return {**h, "Authorization": f"Bearer {token}"} if token else h


def _listen_ends(client, path: str, headers: dict, within: float = 3.0) -> tuple[int, str]:
    out: dict = {}

    def run():
        with client.stream("POST", path, headers=headers, json={
                "jsonrpc": "2.0", "id": 2, "method": "subscriptions/listen",
                "params": {"_meta": META, "notifications": {"toolsListChanged": True}}}) as r:
            out["answer"] = (r.status_code, r.read().decode())

    worker = threading.Thread(target=run, daemon=True)
    started = time.monotonic()
    worker.start()
    worker.join(within)
    assert "answer" in out, f"subscriptions/listen still open after {time.monotonic() - started:.1f} s"
    return out["answer"]


def _discover(client, path: str, headers: dict) -> dict:
    r = client.post(path, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "server/discover",
                                                 "params": {"_meta": META}})
    assert r.status_code == 200, r.text
    return r.json()["result"]["capabilities"]


def test_the_bridge_offers_no_listen_stream_on_the_modern_protocol(env):  # noqa: F811 (the fixture from test_bridge)
    c = env["client"]
    _, tokens = oauth(c, register(c, FakeDevice()))
    caps = _discover(c, "/mcp", _headers("server/discover", tokens["access_token"]))
    assert not (caps.get("tools") or {}).get("listChanged")
    status, body = _listen_ends(c, "/mcp", _headers("subscriptions/listen", tokens["access_token"]))
    assert '"error"' in body and "notifications/subscriptions/ack" not in body, (status, body[:200])
    tools = c.post("/mcp", headers=_headers("tools/list", tokens["access_token"]),
                   json={"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {"_meta": META}})
    assert tools.status_code == 200 and tools.json()["result"]["tools"]


def test_no_mcp_server_serves_listen():
    from kwcampus.bridge import app as bridge

    for server in (public_http.mcp, bridge.mcp):
        handlers = server._lowlevel_server._request_handlers
        assert "subscriptions/listen" not in handlers and "tools/call" in handlers
