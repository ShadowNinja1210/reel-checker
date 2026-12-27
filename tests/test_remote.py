"""Remote access: only requests carrying the token reach the tools."""
import asyncio
import json
import socket
import time
import urllib.error
import urllib.request

import pytest

import remote


@pytest.fixture(scope="module")
def remote_server(tmp_path_factory, receiver):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    settings = tmp_path_factory.mktemp("cfg") / "settings.json"
    original = remote.SETTINGS_FILE
    remote.SETTINGS_FILE = settings
    remote.save_remote_settings(enabled=True, port=port, public_url="https://laptop.example.ts.net")
    token = remote.ensure_token()
    srv = remote.RemoteServer()
    srv.start()
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield f"http://127.0.0.1:{port}", token
    srv.stop()
    remote.SETTINGS_FILE = original


async def list_tools(url, mode="auto"):
    """Connect like Claude does: probe server/discover (2026-07-28), fall back to initialize."""
    from mcp.client import Client

    async with Client(url, mode=mode) as client:
        tools = await client.list_tools()
        status = await client.call_tool("reel_status", {})
        return sorted(t.name for t in tools.tools), json.loads(status.content[0].text)


def status_code(url, headers=None):
    req = urllib.request.Request(url, data=b"{}", method="POST",
                                 headers={"Content-Type": "application/json", **(headers or {})})
    try:
        return urllib.request.urlopen(req, timeout=5).status
    except urllib.error.HTTPError as e:
        return e.code


def test_token_in_url_path_works(remote_server):
    base, token = remote_server
    names, status = asyncio.run(list_tools(f"{base}/{token}/mcp"))
    assert names == ["get_latest_reel", "get_reel_frames", "reel_status", "watch_reel"]
    assert status["receiver_running"] is True


def test_bearer_header_works(remote_server):
    base, token = remote_server
    req = urllib.request.Request(f"{base}/mcp", method="POST", data=json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                 "Accept": "application/json, text/event-stream"})
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200


def test_modern_clients_use_server_discover_without_fallback(remote_server, capfd):
    base, token = remote_server
    names, _ = asyncio.run(list_tools(f"{base}/{token}/mcp"))
    log = capfd.readouterr().err
    assert "watch_reel" in names
    assert "server/discover -> 200" in log and "initialize" not in log


def test_legacy_initialize_clients_still_work(remote_server):
    base, token = remote_server
    names, _ = asyncio.run(list_tools(f"{base}/{token}/mcp", mode="legacy"))
    assert "watch_reel" in names


@pytest.mark.parametrize("path, headers, expected", [
    ("/mcp", {}, 401),                                         # no token: sign-in challenge
    ("/mcp", {"Authorization": "Bearer wrong-token"}, 401),    # wrong token: sign-in challenge
    ("/wrong-token/mcp", {}, 404),                             # guessed old-style path
    ("/", {}, 404),                                            # browsing to the address
])
def test_requests_without_valid_credentials_are_refused(remote_server, path, headers, expected):
    base, _ = remote_server
    assert status_code(base + path, headers) == expected


def test_connector_url_uses_public_address(remote_server):
    _, token = remote_server
    assert remote.connector_url() == "https://laptop.example.ts.net/mcp"   # no secret in the URL
    assert len(token) >= 40


def test_clients_that_never_send_a_session_id_work(remote_server):
    """Claude's connector follow-up requests arrive without Mcp-Session-Id (seen as 400s in the field)."""
    base, token = remote_server
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}

    def post(body):
        req = urllib.request.Request(f"{base}/{token}/mcp", data=json.dumps(body).encode(), method="POST", headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()

    init = {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "claude-like", "version": "1"}}
    req = urllib.request.Request(f"{base}/{token}/mcp", method="POST", headers=headers,
                                 data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": init}).encode())
    with urllib.request.urlopen(req, timeout=10) as r:
        assert r.status == 200 and r.headers.get("Mcp-Session-Id")   # Claude's check expects an ID...
    assert post({"jsonrpc": "2.0", "method": "notifications/initialized"})[0] == 202
    status, body = post({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})   # ...but never requires it
    assert status == 200 and "watch_reel" in body