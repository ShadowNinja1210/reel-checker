"""Sign-in for the remote connector (OAuth 2.1), so Claude's connectors accept Reel Watcher.

Claude's custom connectors expect a server that can sign them in. The flow:
  1. Claude registers itself as a client (automatic).
  2. Claude opens /authorize in your browser; Reel Watcher shows an approval page.
  3. You type your Reel Watcher passcode; Claude receives an access token (30 days) and a
     refresh token it uses to renew silently.

Tokens are stored only as SHA-256 fingerprints in reel-watcher-data/oauth.json, so the file
can't be used to impersonate Claude. Five wrong passcodes in 10 minutes lock the page briefly.
"""
import asyncio
import hashlib
import hmac
import json
import secrets
import threading
import time
import urllib.request
from html import escape
from urllib.parse import parse_qs, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response
from starlette.routing import Route

from common import DATA, log

ACCESS_TTL = 30 * 24 * 3600
REFRESH_TTL = 365 * 24 * 3600
CODE_TTL = 300
PENDING_TTL = 900
MAX_FAILURES = 5
LOCKOUT_WINDOW = 600
CIMD_CACHE = 24 * 3600   # re-read a client's published identity document daily
SCOPE = "mcp"            # the one permission Reel Watcher grants: use its tools


def _norm(passcode: str) -> str:
    """Ignore dashes, spaces and case, so typing the passcode on a phone is forgiving."""
    return "".join(ch for ch in passcode.upper() if ch.isalnum())


def _fp(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _short_id(client_id: str) -> str:
    """Shortened client_id for logs: a CIMD URL keeps its host and last path part, anything else its first 8 chars."""
    if client_id.startswith("https://"):
        u = urlparse(client_id)
        return f"{u.hostname}/...{u.path[-12:]}"
    return client_id[:8] + "..."


class ReelWatcherOAuth:
    def __init__(self, issuer_url: str, passcode: str, static_token: str, store=None):
        self.issuer = issuer_url.rstrip("/")
        self.passcode = passcode
        self.static_token = static_token
        self.store = store or (DATA / "oauth.json")
        self.lock = threading.Lock()
        self.pending: dict[str, dict] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.failures: list[float] = []
        data = {}
        try:
            data = json.loads(self.store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
        self.clients: dict[str, dict] = data.get("clients", {})
        self.access: dict[str, dict] = data.get("access", {})
        self.refresh: dict[str, dict] = data.get("refresh", {})

    # ---------- persistence ----------
    def _save(self):
        now = time.time()
        self.access = {k: v for k, v in self.access.items() if (v.get("expires_at") or now + 1) > now}
        self.refresh = {k: v for k, v in self.refresh.items() if (v.get("expires_at") or now + 1) > now}
        self.store.parent.mkdir(parents=True, exist_ok=True)
        self.store.write_text(json.dumps({"clients": self.clients, "access": self.access, "refresh": self.refresh}),
                              encoding="utf-8")

    # ---------- clients ----------
    async def get_client(self, client_id: str):
        data = self.clients.get(client_id)
        if _is_metadata_url(client_id) and (not data or data.get("_fetched", 0) < time.time() - CIMD_CACHE):
            data = await asyncio.to_thread(self._fetch_client_document, client_id) or data
        if not data:
            return None
        record = {k: v for k, v in data.items() if not k.startswith("_")}
        if SCOPE not in (record.get("scope") or "").split():
            record["scope"] = " ".join([*(record.get("scope") or "").split(), SCOPE])
        return OAuthClientInformationFull.model_validate(record)

    def _fetch_client_document(self, url: str):
        """Client ID Metadata Document ("Use Claude's published identity"): the client ID is a URL
        whose JSON describes the client. Fetched once a day; nothing is trusted beyond its redirect URIs,
        and every sign-in still needs your passcode."""
        try:
            req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "reel-watcher"})
            with urllib.request.urlopen(req, timeout=10) as r:
                doc = json.loads(r.read(65536))
        except Exception as e:  # noqa: BLE001
            log(f"oauth: couldn't read client identity document {url}: {e}")
            return None
        uris = doc.get("redirect_uris") if isinstance(doc, dict) else None
        if doc.get("client_id") != url or not isinstance(uris, list) or not uris:
            log(f"oauth: client identity document at {url} is invalid")
            return None
        record = {
            "client_id": url,
            "client_name": doc.get("client_name") or urlparse(url).hostname,
            "redirect_uris": uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
            "scope": SCOPE,
            "_fetched": time.time(),
        }
        with self.lock:
            self.clients[url] = record
            self._save()
        log(f"oauth: using published client identity {record['client_name']} ({urlparse(url).hostname})")
        return record

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        with self.lock:
            self.clients[client_info.client_id] = client_info.model_dump(mode="json", exclude_none=True)
            self._save()
        log(f"oauth: registered client {client_info.client_name or client_info.client_id}")

    # ---------- authorization ----------
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        # Diagnostics only: never log code, state or the PKCE challenge/verifier.
        log(f"oauth: /authorize client={_short_id(client.client_id)} redirect_uri={params.redirect_uri} "
            f"scope={' '.join(params.scopes or []) or '-'} resource={params.resource or '-'} "
            f"explicit_redirect={params.redirect_uri_provided_explicitly}")
        request_id = secrets.token_urlsafe(24)
        with self.lock:
            now = time.time()
            self.pending = {k: v for k, v in self.pending.items() if v["created"] > now - PENDING_TTL}
            self.pending[request_id] = {"client_id": client.client_id, "client_name": client.client_name or "Claude",
                                        "params": params, "created": now}
        return f"{self.issuer}/approve?req={request_id}"

    def _locked_out(self) -> bool:
        now = time.time()
        self.failures = [t for t in self.failures if t > now - LOCKOUT_WINDOW]
        return len(self.failures) >= MAX_FAILURES

    def _page(self, request_id: str, client_name: str, message: str = "", status: int = 200) -> HTMLResponse:
        note = f'<p class="err">{escape(message, quote=False)}</p>' if message else ""
        html = f"""<!doctype html><html><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>Reel Watcher sign-in</title>
<style>body{{font-family:system-ui,sans-serif;max-width:26rem;margin:3rem auto;padding:0 1rem;color:#222}}
@media(prefers-color-scheme:dark){{body{{background:#1b1b1b;color:#eee}}input{{background:#2a2a2a;color:#eee}}}}
input{{width:100%;font-size:1.2rem;padding:.6rem;margin:.6rem 0;box-sizing:border-box;border:1px solid #888;border-radius:6px}}
button{{font-size:1rem;padding:.6rem 1.2rem;margin-right:.5rem;border-radius:6px;border:1px solid #888;cursor:pointer}}
.err{{color:#c33}}</style></head><body>
<h2>Allow {escape(client_name)} to use Reel Watcher?</h2>
<p>It will be able to watch Instagram reels on this laptop when you ask it to.
Enter your Reel Watcher passcode to approve.</p>{note}
<form method="post" action="/approve"><input type="hidden" name="req" value="{escape(request_id)}">
<input name="passcode" type="password" autocomplete="off" autofocus placeholder="Passcode">
<button name="decision" value="approve" type="submit">Approve</button>
<button name="decision" value="deny" type="submit">Deny</button></form></body></html>"""
        return HTMLResponse(html, status_code=status, headers={"Cache-Control": "no-store", "X-Frame-Options": "DENY"})

    async def approve_page(self, request: Request) -> Response:
        request_id = request.query_params.get("req", "")
        pending = self.pending.get(request_id)
        if not pending:
            return HTMLResponse("This sign-in link has expired. Start again from Claude.", status_code=400)
        return self._page(request_id, pending["client_name"])

    async def approve_submit(self, request: Request) -> Response:
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode("utf-8", "replace")).items()}
        request_id = form.get("req", "")
        with self.lock:
            pending = self.pending.get(request_id)
        if not pending:
            return HTMLResponse("This sign-in link has expired. Start again from Claude.", status_code=400)
        params: AuthorizationParams = pending["params"]
        if form.get("decision") == "deny":
            with self.lock:
                self.pending.pop(request_id, None)
            log("oauth: sign-in denied")
            return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), error="access_denied",
                                                           state=params.state, iss=self.issuer), status_code=302)
        with self.lock:
            if self._locked_out():
                return self._page(request_id, pending["client_name"],
                                  "Too many wrong passcodes. Wait 10 minutes and try again.", 429)
            if not hmac.compare_digest(_norm(form.get("passcode", "")), _norm(self.passcode)):
                self.failures.append(time.time())
                log("oauth: wrong passcode on the approval page")
                return self._page(request_id, pending["client_name"], "That passcode isn't right.", 401)
            self.pending.pop(request_id, None)
            code = secrets.token_urlsafe(32)
            self.codes[code] = AuthorizationCode(
                code=code, scopes=params.scopes or [], expires_at=time.time() + CODE_TTL,
                client_id=pending["client_id"], code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource,
            )
        redirect = urlparse(str(params.redirect_uri))
        log(f"oauth: sign-in approved for {pending['client_name']}; redirecting to "
            f"{redirect.scheme}://{redirect.netloc}{redirect.path} (code, state, iss attached)")
        # iss (RFC 9207): lets the client confirm the reply came from the server it started with.
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state,
                                                       iss=self.issuer), status_code=302)

    def routes(self) -> list[Route]:
        return [Route("/approve", self.approve_page, methods=["GET"]),
                Route("/approve", self.approve_submit, methods=["POST"])]

    # ---------- tokens ----------
    async def load_authorization_code(self, client, authorization_code: str):
        code = self.codes.get(authorization_code)
        if code and code.client_id == client.client_id and code.expires_at > time.time():
            return code
        return None

    def _issue(self, client_id: str, scopes: list[str], resource) -> OAuthToken:
        access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        now = int(time.time())
        record = {"client_id": client_id, "scopes": scopes, "resource": resource}
        self.access[_fp(access)] = {**record, "expires_at": now + ACCESS_TTL}
        self.refresh[_fp(refresh)] = {**record, "expires_at": now + REFRESH_TTL}
        self._save()
        return OAuthToken(access_token=access, expires_in=ACCESS_TTL,
                          scope=" ".join(scopes) or None, refresh_token=refresh)

    async def exchange_authorization_code(self, client, authorization_code: AuthorizationCode) -> OAuthToken:
        with self.lock:
            self.codes.pop(authorization_code.code, None)
            return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token: str):
        rec = self.refresh.get(_fp(refresh_token))
        if not rec or rec["client_id"] != client.client_id or rec["expires_at"] < time.time():
            return None
        return RefreshToken(token=refresh_token, client_id=rec["client_id"], scopes=rec["scopes"],
                            expires_at=rec["expires_at"], resource=rec.get("resource"))

    async def exchange_refresh_token(self, client, refresh_token: RefreshToken, scopes: list[str]) -> OAuthToken:
        with self.lock:
            self.refresh.pop(_fp(refresh_token.token), None)   # rotate refresh tokens
            return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token: str):
        if self.static_token and hmac.compare_digest(token, self.static_token):
            return AccessToken(token=token, client_id="reel-watcher-static", scopes=[])
        rec = self.access.get(_fp(token))
        if not rec or rec["expires_at"] < time.time():
            return None
        return AccessToken(token=token, client_id=rec["client_id"], scopes=rec["scopes"],
                           expires_at=rec["expires_at"], resource=rec.get("resource"))

    async def revoke_token(self, token) -> None:
        with self.lock:
            self.access.pop(_fp(token.token), None)
            self.refresh.pop(_fp(token.token), None)
            self._save()


def _is_metadata_url(client_id: str) -> bool:
    u = urlparse(client_id)
    if u.scheme == "https" and u.hostname and u.path not in ("", "/"):
        return True
    return u.scheme == "http" and u.hostname in ("127.0.0.1", "localhost")   # local tests only


def patch_resource_metadata(data: dict) -> dict:
    """Protected-resource metadata: say which scope to ask for."""
    data["scopes_supported"] = [SCOPE]
    return data


def challenge(resource_metadata_url: str, had_token: bool) -> str:
    """The 401 WWW-Authenticate value, as in the MCP spec's own example.

    No credentials sent: no error code (RFC 6750 §3.1), just where to sign in and which scope.
    A wrong or expired token: error="invalid_token", so the client knows to sign in again."""
    value = f'Bearer resource_metadata="{resource_metadata_url}", scope="{SCOPE}"'
    if had_token:
        value += ', error="invalid_token", error_description="The access token is invalid or expired"'
    return value


def patch_server_metadata(data: dict) -> dict:
    """Advertise what this server really supports, beyond the library defaults:
    public clients without a secret ("none"), and client identity documents (CIMD)."""
    methods = data.setdefault("token_endpoint_auth_methods_supported", [])
    if "none" not in methods:
        methods.append("none")
    data["client_id_metadata_document_supported"] = True
    data["authorization_response_iss_parameter_supported"] = True
    return data


def generate_passcode() -> str:
    """Easy to type on a phone, hard to guess: 12 characters from an unambiguous alphabet (~60 bits)."""
    alphabet = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
    raw = "".join(secrets.choice(alphabet) for _ in range(12))
    return "-".join(raw[i:i + 4] for i in range(0, 12, 4))