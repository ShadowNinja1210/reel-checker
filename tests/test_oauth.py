"""The sign-in flow Claude's connectors use (OAuth 2.1 + PKCE + dynamic client registration)."""
import base64
import hashlib
import json
import re
import secrets
import socket
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

import remote

REDIRECT = "https://claude.ai/api/mcp/auth_callback"


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


http = urllib.request.build_opener(NoRedirect)


def call(url, data=None, headers=None, method=None, form=False):
    body = None
    headers = dict(headers or {})
    if data is not None:
        if form:
            body = urllib.parse.urlencode(data).encode()
            headers.setdefault("Content-Type", "application/x-www-form-urlencoded")
        else:
            body = json.dumps(data).encode()
            headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=headers, method=method or ("POST" if body else "GET"))
    try:
        with http.open(req, timeout=10) as r:
            return r.status, dict(r.headers), r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read().decode()


MCP_HEADERS = {"Accept": "application/json, text/event-stream", "MCP-Protocol-Version": "2026-07-28",
               "Mcp-Method": "server/discover"}


def hdr(method="server/discover", token=None):
    h = {**MCP_HEADERS, "Mcp-Method": method}
    if token:
        h["Authorization"] = f"Bearer {token}"
    return h
DISCOVER = {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {"_meta": {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "Anthropic/ClaudeAI", "version": "1.0.0"},
    "io.modelcontextprotocol/clientCapabilities": {}}}}


@pytest.fixture(scope="module")
def site(tmp_path_factory, receiver):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    original = remote.SETTINGS_FILE
    remote.SETTINGS_FILE = tmp_path_factory.mktemp("cfg") / "settings.json"
    remote.save_remote_settings(enabled=True, port=port, public_url=base)
    token, passcode = remote.ensure_token(), remote.ensure_passcode()
    srv = remote.RemoteServer()
    srv.start()
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.1)
    yield base, token, passcode
    srv.stop()
    remote.SETTINGS_FILE = original


def sign_in(base, passcode, wrong_first=False):
    """Everything Claude does to connect, step by step. Returns the token response."""
    # 1. Unauthenticated discover -> one Bearer challenge pointing at the resource metadata
    status, headers, _ = call(f"{base}/mcp", DISCOVER, MCP_HEADERS)
    assert status == 401
    challenge = headers.get("www-authenticate") or headers.get("WWW-Authenticate")
    assert challenge.count("Bearer") == 1 and "resource_metadata=" in challenge
    assert "error=" not in challenge and 'scope="mcp"' in challenge   # the MCP spec's form for "please sign in"
    assert "error=" not in challenge            # no credentials sent: no error code (RFC 6750 3.1)
    prm_url = re.search(r'resource_metadata="([^"]+)"', challenge).group(1)
    scope = re.search(r'scope="([^"]+)"', challenge).group(1)
    # 2. Resource + authorization-server metadata
    prm = json.loads(call(prm_url)[2])
    assert prm["resource"].rstrip("/") == f"{base}/mcp" and prm["scopes_supported"] == ["mcp"] and scope in prm["scopes_supported"]
    asm = json.loads(call(f"{prm['authorization_servers'][0].rstrip('/')}/.well-known/oauth-authorization-server")[2])
    # 3. Dynamic client registration
    status, _, body = call(asm["registration_endpoint"], {"client_name": "Claude", "redirect_uris": [REDIRECT],
                                                         "grant_types": ["authorization_code", "refresh_token"],
                                                         "response_types": ["code"],
                                                         "token_endpoint_auth_method": "none"})
    assert status == 201, body
    client = json.loads(body)
    # 4. Authorize with PKCE -> our approval page
    verifier = secrets.token_urlsafe(48)
    challenge_s256 = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = urllib.parse.urlencode({"response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
                                "code_challenge": challenge_s256, "code_challenge_method": "S256",
                                "state": "xyz", "resource": f"{base}/mcp", "scope": scope})
    status, headers, _ = call(f"{asm['authorization_endpoint']}?{q}")
    assert status == 302
    approve_url = headers["location"] if "location" in headers else headers["Location"]
    assert "/approve?req=" in approve_url
    status, _, page = call(approve_url)
    assert status == 200 and "Reel Watcher passcode" in page
    req_id = urllib.parse.parse_qs(urllib.parse.urlparse(approve_url).query)["req"][0]
    if wrong_first:
        status, _, page = call(f"{base}/approve", {"req": req_id, "passcode": "WRONG-CODE-0000",
                                                    "decision": "approve"}, form=True)
        assert status == 401 and "isn't right" in page
    # 5. Approve with the passcode, typed casually (lowercase, no dashes)
    status, headers, _ = call(f"{base}/approve", {"req": req_id, "passcode": passcode.lower().replace("-", ""),
                                                   "decision": "approve"}, form=True)
    assert status == 302
    back = urllib.parse.urlparse(headers.get("location") or headers["Location"])
    params = urllib.parse.parse_qs(back.query)
    assert back.geturl().startswith(REDIRECT) and params["state"] == ["xyz"]
    # 6. Exchange the code
    status, _, body = call(asm["token_endpoint"], {"grant_type": "authorization_code", "code": params["code"][0],
                                                   "redirect_uri": REDIRECT, "client_id": client["client_id"],
                                                   "code_verifier": verifier}, form=True)
    assert status == 200, body
    return json.loads(body), client, asm


def test_full_sign_in_then_tools_work(site):
    base, _, passcode = site
    tokens, client, asm = sign_in(base, passcode, wrong_first=True)
    status, _, body = call(f"{base}/mcp", DISCOVER, hdr(token=tokens["access_token"]))
    assert status == 200 and '"supportedVersions"' in body
    status, _, body = call(f"{base}/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": DISCOVER["params"]},
                           hdr("tools/list", tokens["access_token"]))
    assert status == 200 and "watch_reel" in body
    # Silent renewal with the refresh token (rotated)
    status, _, body = call(asm["token_endpoint"], {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"],
                                                   "client_id": client["client_id"]}, form=True)
    assert status == 200, body
    renewed = json.loads(body)
    assert renewed["access_token"] != tokens["access_token"]
    assert call(f"{base}/mcp", DISCOVER, hdr(token=renewed["access_token"]))[0] == 200


def test_tokens_are_stored_only_as_fingerprints(site):
    base, _, passcode = site
    tokens, _, _ = sign_in(base, passcode)
    stored = (remote.DATA / "oauth.json").read_text()
    assert tokens["access_token"] not in stored and tokens["refresh_token"] not in stored


def test_bad_tokens_are_refused_with_invalid_token(site):
    base, _, _ = site
    status, headers, _ = call(f"{base}/mcp", DISCOVER, hdr(token="nope"))
    challenge = headers.get("www-authenticate") or headers.get("WWW-Authenticate")
    assert status == 401 and 'error="invalid_token"' in challenge and 'scope="mcp"' in challenge


def test_old_token_url_and_static_bearer_still_work(site):
    base, token, _ = site
    assert call(f"{base}/{token}/mcp", DISCOVER, MCP_HEADERS)[0] == 200
    assert call(f"{base}/mcp", DISCOVER, hdr(token=token))[0] == 200


def test_deny_sends_access_denied(site):
    base, _, _ = site
    asm = json.loads(call(f"{base}/.well-known/oauth-authorization-server")[2])
    client = json.loads(call(asm["registration_endpoint"], {"client_name": "C", "redirect_uris": [REDIRECT],
                                                            "token_endpoint_auth_method": "none"})[2])
    q = urllib.parse.urlencode({"response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
                                "code_challenge": "x" * 43, "code_challenge_method": "S256", "state": "s"})
    approve_url = call(f"{asm['authorization_endpoint']}?{q}")[1]
    approve_url = approve_url.get("location") or approve_url["Location"]
    req_id = urllib.parse.parse_qs(urllib.parse.urlparse(approve_url).query)["req"][0]
    status, headers, _ = call(f"{base}/approve", {"req": req_id, "decision": "deny"}, form=True)
    assert status == 302 and "error=access_denied" in (headers.get("location") or headers["Location"])


def test_repeated_wrong_passcodes_lock_the_page(site):
    import oauth
    base, _, passcode = site
    asm = json.loads(call(f"{base}/.well-known/oauth-authorization-server")[2])
    client = json.loads(call(asm["registration_endpoint"], {"client_name": "C", "redirect_uris": [REDIRECT],
                                                            "token_endpoint_auth_method": "none"})[2])
    q = urllib.parse.urlencode({"response_type": "code", "client_id": client["client_id"], "redirect_uri": REDIRECT,
                                "code_challenge": "y" * 43, "code_challenge_method": "S256", "state": "s"})
    loc = call(f"{asm['authorization_endpoint']}?{q}")[1]
    req_id = urllib.parse.parse_qs(urllib.parse.urlparse(loc.get("location") or loc["Location"]).query)["req"][0]
    codes = [call(f"{base}/approve", {"req": req_id, "passcode": f"BAD{i}", "decision": "approve"}, form=True)[0]
             for i in range(oauth.MAX_FAILURES + 1)]
    assert codes[-1] == 429
    # even the right passcode is refused while locked
    assert call(f"{base}/approve", {"req": req_id, "passcode": passcode, "decision": "approve"}, form=True)[0] == 429
    import server   # unlock again so later tests can sign in
    server.mcp._auth_server_provider.failures.clear()


def test_metadata_advertises_public_clients_and_published_identity(site):
    base, _, _ = site
    meta = json.loads(call(f"{base}/.well-known/oauth-authorization-server")[2])
    assert "none" in meta["token_endpoint_auth_methods_supported"]
    assert meta["client_id_metadata_document_supported"] is True


def test_sign_in_with_claudes_published_identity(site):
    """'Use Claude's published identity' (CIMD): the client ID is a URL to a JSON document."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    base, _, passcode = site
    holder = {}

    class Doc(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            body = json.dumps({"client_id": holder["url"], "client_name": "Claude (published identity)",
                               "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none"}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    doc_server = ThreadingHTTPServer(("127.0.0.1", 0), Doc)
    holder["url"] = f"http://127.0.0.1:{doc_server.server_address[1]}/oauth/claude-client.json"
    threading.Thread(target=doc_server.serve_forever, daemon=True).start()
    try:
        asm = json.loads(call(f"{base}/.well-known/oauth-authorization-server")[2])
        verifier = secrets.token_urlsafe(48)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        q = urllib.parse.urlencode({"response_type": "code", "client_id": holder["url"], "redirect_uri": REDIRECT,
                                    "code_challenge": challenge, "code_challenge_method": "S256", "state": "cimd",
                                    "resource": f"{base}/mcp", "scope": "mcp"})
        status, headers, body = call(f"{asm['authorization_endpoint']}?{q}")
        assert status == 302, body
        loc = headers.get("location") or headers["Location"]
        req_id = urllib.parse.parse_qs(urllib.parse.urlparse(loc).query)["req"][0]
        assert "published identity" in call(loc)[2]
        status, headers, _ = call(f"{base}/approve", {"req": req_id, "passcode": passcode, "decision": "approve"}, form=True)
        assert status == 302
        code = urllib.parse.parse_qs(urllib.parse.urlparse(headers.get("location") or headers["Location"]).query)["code"][0]
        status, _, body = call(asm["token_endpoint"], {"grant_type": "authorization_code", "code": code,
                                                       "redirect_uri": REDIRECT, "client_id": holder["url"],
                                                       "code_verifier": verifier}, form=True)
        assert status == 200, body
        token = json.loads(body)["access_token"]
        assert call(f"{base}/mcp", DISCOVER, hdr(token=token))[0] == 200
    finally:
        doc_server.shutdown()

def test_static_client_from_add_client_is_a_public_claude_client(tmp_path):
    import asyncio
    import oauth
    store = tmp_path / "oauth.json"
    client_id = remote.add_static_client(store=store)
    assert client_id.startswith("reel-watcher-")
    assert remote.add_static_client("my-client", store=store) == "my-client"   # earlier clients are kept
    provider = oauth.ReelWatcherOAuth("https://example.ts.net", "PASS", "tok", store=store)
    client = asyncio.run(provider.get_client(client_id))
    assert client.token_endpoint_auth_method == "none" and client.client_secret is None
    assert {str(u) for u in client.redirect_uris} == set(remote.CLAUDE_CALLBACKS)
    assert "mcp" in client.scope.split()
    assert asyncio.run(provider.get_client("my-client")) is not None
