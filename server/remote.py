"""Remote access, so Claude on your phone or in a browser can use Reel Watcher while this laptop is on.

Claude's servers connect to a public HTTPS address (Tailscale Funnel) that forwards to this
machine's port 8766. Claude signs in once (OAuth): it opens a Reel Watcher approval page where you
type your passcode, then uses an access token it renews by itself. The connector URL is a plain
https://<your-address>/mcp with no secret in it.

Older setups keep working: https://<your-address>/<token>/mcp and "Authorization: Bearer <token>"
are still accepted. Only the Reel Watcher tools are exposed; the receiver the extension uses
stays local-only.

Setup (prints the URL and passcode to use in Claude):
    venv\\Scripts\\python.exe remote.py setup
"""
import hmac
import json
import os
import secrets
import shutil
import subprocess
import sys
import threading
from pathlib import Path

from common import DATA, log

SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"
DEFAULTS = {"enabled": False, "port": 8766, "token": "", "public_url": "", "passcode": ""}


def load_settings() -> dict:
    try:
        return json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def remote_settings() -> dict:
    return {**DEFAULTS, **load_settings().get("remote_access", {})}


def save_remote_settings(**changes) -> dict:
    data = load_settings()
    data["remote_access"] = {**remote_settings(), **changes}
    SETTINGS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data["remote_access"]


def ensure_token() -> str:
    token = remote_settings()["token"]
    if len(token) < 32:
        token = secrets.token_urlsafe(32)   # 256 bits
        save_remote_settings(token=token)
    return token


def detect_tailscale_url() -> str:
    """https://<machine>.<tailnet>.ts.net if Tailscale is installed and signed in, else ''."""
    exe = shutil.which("tailscale") or r"C:\Program Files\Tailscale\tailscale.exe"
    if not Path(exe).exists() and not shutil.which("tailscale"):
        return ""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, timeout=10, creationflags=flags)
        name = json.loads(out.stdout or b"{}").get("Self", {}).get("DNSName", "").rstrip(".")
        return f"https://{name}" if name else ""
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""


def ensure_passcode() -> str:
    from oauth import generate_passcode

    passcode = remote_settings()["passcode"]
    if len(passcode) < 12:
        passcode = generate_passcode()
        save_remote_settings(passcode=passcode)
    return passcode


def public_base() -> str:
    return (remote_settings()["public_url"] or detect_tailscale_url()).rstrip("/")


def connector_url() -> str:
    base = public_base()
    return f"{base}/mcp" if base else ""


def describe_rpc(raw: bytes) -> str:
    """'initialize v2025-06-18 ' / 'tools/call watch_reel ' etc. for the log. Never logs arguments."""
    try:
        data = json.loads(raw or b"null")
    except ValueError:
        return ""
    parts = []
    for msg in data if isinstance(data, list) else [data]:
        if not isinstance(msg, dict) or "method" not in msg:
            continue
        params = msg.get("params") or {}
        extra = params.get("protocolVersion") if msg["method"] == "initialize" else params.get("name")
        parts.append(msg["method"] + (f" v{extra}" if msg["method"] == "initialize" else f" {extra}" if extra else ""))
    return (", ".join(parts) + " ") if parts else ""


HANDSHAKE = ("initialize", "server/discover")


def _rewrite_challenge(message: dict, had_token: bool) -> dict:
    """Replace the library's 401 challenge with the MCP spec's form (see oauth.challenge)."""
    import re

    from oauth import challenge

    headers = message.get("headers", [])
    old = next((v.decode("latin-1") for k, v in headers if k.lower() == b"www-authenticate"), "")
    found = re.search(r'resource_metadata="([^"]+)"', old)
    if not found:
        return message
    kept = [(k, v) for k, v in headers if k.lower() != b"www-authenticate"]
    kept.append((b"www-authenticate", challenge(found.group(1), had_token).encode()))
    return {**message, "headers": kept}
_TOKENISH = __import__("re").compile(r"/[A-Za-z0-9_-]{30,}(?=/|$)")


def _hide_tokens(path: str) -> str:
    """Also hide old or mistyped tokens (any long token-like path segment)."""
    return _TOKENISH.sub("/<token>", path)
HIDDEN_HEADERS = {b"authorization", b"cookie", b"x-forwarded-for", b"tailscale-user-login",
                  b"tailscale-user-name", b"tailscale-user-profile-pic"}


def _wants_detail(rpc: str, status: int) -> bool:
    """Full detail only for handshakes and errors: they carry no tool arguments or results."""
    return rpc.startswith(HANDSHAKE) or status >= 400


def _log_exchange(req_headers: dict, req_body: bytes, reply: dict, token: str):
    hide = lambda b: b.decode("latin-1", "replace").replace(token, "<token>")
    shown = {hide(k): ("<hidden>" if k.lower() in HIDDEN_HEADERS else hide(v)) for k, v in req_headers.items()}
    log("remote detail >>> request headers: " + json.dumps(shown))
    log("remote detail >>> request body: " + hide(req_body[:2000]))
    log("remote detail <<< reply headers: " + json.dumps({hide(k): hide(v) for k, v in reply["headers"]}))
    log("remote detail <<< reply body: " + hide(bytes(reply["body"][:3000])))


class TokenGate:
    """ASGI wrapper in front of the MCP app: logging, the legacy token URL, and small compatibility fixes.

    With sign-in enabled the MCP app itself rejects requests without a valid access token (401 plus
    the standard challenge that points Claude at the sign-in metadata). Without it, only requests
    carrying the static token get through.
    """

    def __init__(self, app, token: str, oauth: bool = False):
        self.app = app
        self.token = token
        self.oauth = oauth
        self.secret_path = f"/{token}/mcp"

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            return await self.app(scope, receive, send)
        if scope["type"] != "http":
            return
        path = scope.get("path", "")
        headers = dict(scope.get("headers") or [])
        auth = headers.get(b"authorization", b"").decode("latin-1")
        method = scope.get("method", "?")
        shown = _hide_tokens(path.replace(self.token, "<token>"))  # never write tokens to the log
        agent = headers.get(b"user-agent", b"-").decode("latin-1")[:60]
        pv = headers.get(b"mcp-protocol-version", b"").decode("latin-1")
        if pv:
            agent += f", protocol {pv}"
        if hmac.compare_digest(path.rstrip("/"), self.secret_path):
            # Old-style URL with the token in the path: treat it as that token presented properly.
            kept = [(k, v) for k, v in scope.get("headers", []) if k.lower() != b"authorization"]
            scope = {**scope, "path": "/mcp", "raw_path": b"/mcp",
                     "headers": kept + [(b"authorization", f"Bearer {self.token}".encode())]}
        elif not self.oauth and not (path.rstrip("/") == "/mcp" and hmac.compare_digest(auth, f"Bearer {self.token}")):
            log(f"remote: {method} {shown} -> 404 (no valid token) [{agent}]")
            await send({"type": "http.response.start", "status": 404,
                        "headers": [(b"content-type", b"text/plain")]})
            await send({"type": "http.response.body", "body": b"Not found"})
            return

        body = bytearray()
        info = {"rpc": ""}

        async def receive_logged():
            message = await receive()
            if message["type"] == "http.request" and len(body) < 65536:
                body.extend(message.get("body", b""))
                if not message.get("more_body"):
                    info["rpc"] = describe_rpc(bytes(body))
            return message

        if self.oauth and method == "GET" and path.rstrip("/") in METADATA_PATCHES:
            return await self._patched_metadata(scope, receive, send, shown, agent, METADATA_PATCHES[path.rstrip("/")])

        is_mcp = scope["path"].rstrip("/") == "/mcp"
        if method == "DELETE" and is_mcp:
            # "End session": there are no server-side sessions to end, so just say OK.
            log(f"remote: DELETE {shown} -> 200 [{agent}]")
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b""})
            return

        reply = {"status": 0, "headers": [], "body": bytearray()}

        async def send_logged(message):
            if message["type"] == "http.response.start":
                log(f"remote: {method} {shown} {info['rpc']}-> {message['status']} [{agent}]")
                if message["status"] == 401 and self.oauth:
                    message = _rewrite_challenge(message, had_token=b"authorization" in headers)
                if info["rpc"].startswith("initialize") and message["status"] == 200:
                    # Hand out a session ID (Claude's connection check expects one), but the server
                    # is stateless, so later requests work with or without it.
                    message = {**message, "headers": [*message.get("headers", []),
                                                      (b"mcp-session-id", secrets.token_hex(16).encode())]}
                reply.update(status=message["status"], headers=message.get("headers", []))
            elif message["type"] == "http.response.body":
                if len(reply["body"]) < 3000:
                    reply["body"].extend(message.get("body", b""))
                if not message.get("more_body") and is_mcp and _wants_detail(info["rpc"], reply["status"]):
                    _log_exchange(headers, bytes(body), reply, self.token)
            await send(message)

        await self.app(scope, receive_logged, send_logged)


async def _patched_metadata_impl(self, scope, receive, send, shown, agent, patch_name):
    import oauth

    patch = getattr(oauth, patch_name)
    start, chunks = {}, []

    async def capture(message):
        if message["type"] == "http.response.start":
            start.update(message)
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await self.app(scope, receive, capture)
    body = b"".join(chunks)
    if start.get("status") == 200:
        body = json.dumps(patch(json.loads(body))).encode()
    headers = [(k, v) for k, v in start.get("headers", []) if k.lower() != b"content-length"]
    headers.append((b"content-length", str(len(body)).encode()))
    log(f"remote: GET {shown} -> {start.get('status')} [{agent}]")
    await send({"type": "http.response.start", "status": start.get("status", 500), "headers": headers})
    await send({"type": "http.response.body", "body": body})


TokenGate._patched_metadata = _patched_metadata_impl
METADATA_PATCHES = {
    "/.well-known/oauth-authorization-server": "patch_server_metadata",
    "/.well-known/oauth-protected-resource/mcp": "patch_resource_metadata",
}


def build_app(token: str):
    from mcp.server.transport_security import TransportSecuritySettings

    import server

    base = public_base()
    if base:
        from mcp.server.auth.provider import ProviderTokenVerifier
        from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions

        from oauth import ReelWatcherOAuth

        provider = ReelWatcherOAuth(base, ensure_passcode(), token)
        server.mcp.settings.auth = AuthSettings(
            issuer_url=base,
            resource_server_url=f"{base}/mcp",
            client_registration_options=ClientRegistrationOptions(
                enabled=True, valid_scopes=["mcp"], default_scopes=["mcp"]),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=False,
        )
        server.mcp._auth_server_provider = provider
        server.mcp._token_verifier = ProviderTokenVerifier(provider)
        server.mcp._custom_starlette_routes = provider.routes()
    else:
        log("remote: no public address known, so sign-in is off; only the token URL works. Run 'remote.py setup'.")

    # stateless_http: every request stands alone (Claude's 2026-07-28 connector has no sessions;
    # older clients get the initialize handshake plus a session ID that is never required).
    # transport_security: requests arrive with the public host name (e.g. laptop.tailnet.ts.net),
    # which the default localhost-only host check would reject. Sign-in / token is the protection.
    app = server.mcp.streamable_http_app(
        stateless_http=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    return TokenGate(app, token, oauth=bool(base))


class RemoteServer:
    """Runs the remote MCP endpoint in a background thread (used by the tray app)."""

    def __init__(self):
        self.server = None
        self.thread = None

    @property
    def running(self) -> bool:
        return bool(self.thread and self.thread.is_alive())

    def start(self):
        if self.running:
            return
        import uvicorn

        s = remote_settings()
        app = build_app(ensure_token())
        config = uvicorn.Config(app, host="127.0.0.1", port=int(s["port"]), log_level="warning", access_log=False)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        log(f"Remote access listening on http://127.0.0.1:{s['port']} (sign-in required)")

    def stop(self):
        if self.server:
            self.server.should_exit = True
        if self.thread:
            self.thread.join(timeout=5)
        self.server = self.thread = None
        log("Remote access stopped")


def _setup():
    s = save_remote_settings(enabled=True)
    ensure_token()
    passcode = ensure_passcode()
    detected = detect_tailscale_url()
    if detected and not s["public_url"]:
        save_remote_settings(public_url=detected)
    url = connector_url()
    print("\nRemote access is enabled. Restart the tray app (right-click > Quit, then start it again).\n")
    print("1. Make this laptop reachable from the internet (one time):")
    print("   Install Tailscale (tailscale.com/download), sign in, then run:")
    print(f"     tailscale funnel --bg {s['port']}")
    print("   If it asks you to enable Funnel or HTTPS, open the link it prints and approve.\n")
    if url:
        print("2. In Claude (your PERSONAL account) > Settings > Connectors > Add custom connector:")
        print("     Name: Reel Watcher")
        print(f"     URL:  {url}")
        print("   Let Claude detect the sign-in method (it should pick 'Sign in now'), then Add and Connect.")
        print("   A Reel Watcher page opens: enter this passcode and click Approve:")
        print(f"     Passcode: {passcode}")
        print("   Keep the passcode private. The URL itself contains no secret.\n")
    else:
        print("2. Tailscale wasn't detected yet. After step 1, run this command again to get your URL.")
        print("   Using ngrok or another tunnel instead? Save its address with:")
        print("     venv\\Scripts\\python.exe remote.py set-url https://your-address\n")


CLAUDE_CALLBACKS = ["https://claude.ai/api/mcp/auth_callback", "https://claude.com/api/mcp/auth_callback"]


def add_static_client(client_id: str = "", store=None) -> str:
    """Pre-register a public OAuth client for Claude's "OAuth Client ID" connector setting.
    No secret: PKCE and the approval-page passcode protect the sign-in. Returns the client ID."""
    store = store or (DATA / "oauth.json")
    client_id = client_id or "reel-watcher-" + secrets.token_hex(8)
    try:
        data = json.loads(store.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    data.setdefault("clients", {})[client_id] = {
        "client_id": client_id, "client_name": "Claude", "redirect_uris": CLAUDE_CALLBACKS,
        "token_endpoint_auth_method": "none", "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"], "scope": "mcp",
    }
    data.setdefault("access", {})
    data.setdefault("refresh", {})
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(json.dumps(data), encoding="utf-8")
    return client_id


def _main(argv):
    cmd = argv[1] if len(argv) > 1 else "show"
    if cmd == "setup":
        _setup()
    elif cmd == "add-client":
        client_id = add_static_client(argv[2] if len(argv) > 2 else "")
        print("Static OAuth client saved. Restart the tray app, then in the Claude connector's advanced settings:")
        print(f"  OAuth Client ID: {client_id}")
        print("  OAuth Client Secret: leave empty (public client)")
    elif cmd == "set-url" and len(argv) > 2:
        save_remote_settings(public_url=argv[2].rstrip("/"))
        print("Saved. Connector URL:", connector_url())
    elif cmd == "new-passcode":
        save_remote_settings(passcode="")
        print("New passcode:", ensure_passcode())
        print("Restart the tray app. Existing sign-ins keep working; use 'reset-signins' to end them too.")
    elif cmd == "reset-signins":
        (DATA / "oauth.json").unlink(missing_ok=True)
        print("All sign-ins removed. Restart the tray app; Claude will ask you to sign in again.")
    elif cmd == "new-token":
        save_remote_settings(token="")
        ensure_token()
        print("New static token created (used only by the old /<token>/mcp URL). Restart the tray app.")
    elif cmd == "disable":
        save_remote_settings(enabled=False)
        print("Remote access disabled. Restart the tray app.")
    else:
        s = remote_settings()
        print("enabled:", s["enabled"], "| port:", s["port"])
        print("connector URL:", connector_url() or "(not available yet; run 'remote.py setup')")
        print("passcode:", s["passcode"] or "(not created yet; run 'remote.py setup')")


if __name__ == "__main__":
    _main(sys.argv)