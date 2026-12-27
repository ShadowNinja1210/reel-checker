# Reel Watcher: project context for Claude Code

Personal tool. It lets Claude "watch" an Instagram reel: a Chrome extension plays the
reel, captures frames and audio, a local Python server builds a contact sheet + transcript, and an MCP
server hands the result to Claude. One reel at a time, on request. Never bulk.

Owner's preferences: Windows + PowerShell. Keep explanations practical. When changing code, run the
tests. Never print or log secrets (token, passcode, OAuth tokens). Never overwrite `server/settings.json`.

---

## 1. Layout and how the pieces fit

```
reel-watcher/                       <- this folder (run `claude` here)
  extension/   background.js, manifest.json      Chrome MV3 extension, v0.4.6, loaded unpacked
  server/      server.py      MCP server (tools). Claude Desktop runs it over stdio.
               receiver.py    HTTP receiver on 127.0.0.1:8765 for the extension (jobs, frames, audio)
               pipeline.py    contact sheet, keyframes, Whisper transcript (2x audio restored to 1x)
               tray.py        system-tray app: runs receiver + remote MCP (port 8766), status icon
               remote.py      remote MCP over HTTP for claude.ai/phone: TokenGate wrapper, setup CLI
               oauth.py       OAuth 2.1 authorization server for the remote connector (passcode page)
               common.py      paths, status file, Instagram URL validation
               settings.json  USER SETTINGS - never overwrite (settings.example.json is the template)
               venv/          Python 3.12 venv, MCP SDK 2.3 (mcp>=2.3,<3)
  tests/       pytest suite (46 tests): pipeline, flow, links, remote, oauth
```

Data folder: `%USERPROFILE%\reel-watcher-data\` holding `current\` (latest capture), `status.json`,
`receiver.log`, `oauth.json` (OAuth clients + token fingerprints).

**Local flow (works):** Claude Desktop runs `server.py` (stdio) and calls `watch_reel(url)`. The job is
queued at the receiver. The extension polls `/job`, opens the reel in a popup window, plays at 2x, grabs
frames from the `<video>` element, records audio via `captureStream`, and posts to the receiver. The
pipeline produces a contact sheet, keyframes and a Whisper transcript. The tool returns a brief result
(about 1,200 tokens for a 2-minute reel). `get_reel_frames(seconds)` returns sharp frames on request.

**Remote flow (in progress):** claude.ai or the phone reaches the remote connector. Claude's servers hit
`https://your-machine.your-tailnet.ts.net/mcp` (Tailscale Funnel, port 443) which forwards to
127.0.0.1:8766 (TokenGate, then the MCP app with OAuth). Tools are the same; the receiver stays local.

### Tools
`watch_reel(url, detail="brief"|"standard"|"full")`, `get_latest_reel(detail)`,
`get_reel_frames(seconds: list[float])` (max 4), `reel_status()`.

### Key settings (`server/settings.json`)
`whisper_model` (large-v3-turbo), `whisper_device` (auto/cuda/cpu), `chrome_autostart`,
`chrome_profile_directory`, `remote_access{enabled, port 8766, token, public_url, passcode}`.
`public_url` is currently `https://your-machine.your-tailnet.ts.net`.

---

## 2. What works

- End-to-end capture from Claude Desktop (local stdio), including the paste-a-link flow.
- GPU Whisper (RTX, 6 GB): CUDA libraries installed into the venv from PyPI wheels; automatic CPU fallback.
- 2x playback with audio slowed back to 1x for Whisper (PyAV atempo); transcript timestamps match the reel.
- Robust capture: stops on the video's real end or loop, restarts if Instagram swaps the `<video>`
  element, records every audio track segment and joins them, trims the audio to the reel's length,
  drops duplicate loading frames.
- Token-light results: brief (default), standard, full; exact image-token counts reported.
- Tray app with status colours, notifications, Start with Windows, remote toggle, copy URL/passcode.
- Claude Code **Remote Control** works as a phone workaround (uses the local MCP), but the owner wants a
  connector.
- Reel Watcher's OAuth passes the **official MCP SDK OAuth clients, 1.30 and 2.3** (2026-07-28 checks:
  state, iss, issuer match): register, authorize, approval page, callback, `/token`, tools.

---

## 3. Remote connector: history (what failed and what we changed)

| # | Symptom in logs/UI | Cause found | Fix |
|---|---|---|---|
| 1 | Funnel 502 | nothing listening on 8766 (old tray app without remote, or remote failed to start) | kill leftovers, restart the tray app |
| 2 | Claude-User POST 200 then 400 "Missing session ID" | stateful MCP sessions; Claude doesn't send the session ID back | `stateless_http=True` |
| 3 | Check expects a session ID | Claude's check wanted `Mcp-Session-Id` on initialize | TokenGate injects a session ID, never requires it |
| 4 | `server/discover` 400 | Claude speaks MCP 2026-07-28; SDK 1.30 didn't support it | migrated to MCP SDK 2.3 (`MCPServer`) |
| 5 | discover 200, then stop | empty `serverInfo.version`; ttlMs 0; extra capabilities | version 0.5.2, ttlMs 1h, tools-only capability |
| 6 | Still stops; GitHub reports say claude.ai connectors assume OAuth and no-auth servers fail | | implemented OAuth (`oauth.py`): DCR, PKCE, passcode approval page, hashed tokens |
| 7 | Claude reads metadata then no `/register` | metadata lacked `none` auth method and CIMD | advertise `none`, support Client ID Metadata Documents |
| 8 | "Your connection stopped working" | 401 had `error="invalid_token"` without a token | spec-form challenge: `Bearer resource_metadata=..., scope="mcp"` (error only if a token was sent) |
| 9 | Browser now opens; approve works; Claude says **"Authorization with Reel Watcher failed"**, **no `POST /token`** | unknown (Claude side?) | added RFC 9207 `iss` to the reply and advertised it (latest `oauth.py`; untested against Claude yet) |

Other things learned:
- Claude's servers only reach port **443** (Funnel on 8443 was "couldn't reach").
- Claude seems to cache failures per connector or URL. Renaming the Tailscale machine (to
  `reel-watcher`) gave a fresh hostname. After a rename: `tailscale funnel reset` then
  `tailscale funnel --bg 8766`.
- Internet scanners hit `GET /` (404). That's normal.
- An account mismatch in the browser was ruled out (the same failure in the personal Chrome profile).
- Claude's broker User-Agents: `python-httpx/0.28.1` (checks, `/register`) and `Claude-User` (MCP calls).

---

## 4. Current state and next steps

**Open problem:** after approval, the browser lands on `https://claude.ai/api/mcp/auth_callback?code=…&state=…`
(and now `iss`), and Claude reports "Authorization failed" without calling `/token`. Reference clients
succeed against the same server.

Next steps, in order:
1. **Confirm the latest `oauth.py` (with `iss`) is installed**, restart the tray app, then Reconnect and
   approve. Success looks like: `POST /token -> 200`, then `Claude-User` `server/discover` and
   `tools/list` 200.
2. **Add diagnostics at `/authorize`:** log `redirect_uri`, `client_id` (shortened), `scope`, `resource`
   and the host of the final redirect (never `code`, `state` or the verifier). Check whether Claude's
   `redirect_uri` is claude.ai or claude.com, and whether `resource` exactly equals
   `https://your-machine.your-tailnet.ts.net/mcp`.
3. Try the **"Use your own OAuth client"** option: pre-register a static public client in
   `oauth.json` (redirect URIs `https://claude.ai/api/mcp/auth_callback` and
   `https://claude.com/api/mcp/auth_callback`, `token_endpoint_auth_method: none`, scope `mcp`). Add a
   `remote.py add-client` command. This exercises a different Claude code path.
4. If Claude still never calls `/token`: send the support report (section 7) with the latest `ofid_` codes.
5. Fallback option the owner raised: **Clerk** as the authorization server (Reel Watcher becomes a
   resource server verifying Clerk JWTs via `token_verifier`). Public sign-ups must be restricted to
   the owner's email. Only worth it if steps 1 to 4 fail.
6. After it works: run `remote.py new-passcode` and `remote.py new-token`, consider trimming the `remote detail` logging, and update the README with the OAuth setup.

---

## 5. Regular commands (PowerShell)

```powershell
cd <repo folder>\server

# Run the tray app with a visible log (debugging)
venv\Scripts\python.exe tray.py
# Run it hidden (everyday use)
Start-Process venv\Scripts\pythonw.exe tray.py

# Leftover processes: ports must be free before starting
netstat -ano | findstr "LISTENING" | findstr ":8765 :8766"
Stop-Process -Id <pid> -Force
# Note: the venv pythonw.exe is a launcher; the real python process has a different PID and its
# command line may not contain "reel-watcher". Kill by the PID netstat shows.
# Claude Desktop auto-starts a hidden tray app if none is running, so keep it closed while debugging.

# Remote access
venv\Scripts\python.exe remote.py            # show enabled, URL, passcode
venv\Scripts\python.exe remote.py setup      # enable, detect the Tailscale URL, print URL + passcode
venv\Scripts\python.exe remote.py set-url https://your-machine.your-tailnet.ts.net
venv\Scripts\python.exe remote.py new-passcode
venv\Scripts\python.exe remote.py reset-signins   # deletes oauth.json (all Claude sign-ins)
venv\Scripts\python.exe remote.py new-token       # static token for the legacy /<token>/mcp URL
venv\Scripts\python.exe remote.py disable

# Tailscale Funnel (port 443 only for Claude)
tailscale funnel status
tailscale funnel --bg 8766
tailscale funnel reset

# Public reachability check (phone on mobile data, or any outside network)
#   https://your-machine.your-tailnet.ts.net/.well-known/oauth-authorization-server  -> JSON

# Local MCP smoke test of the public URL (expects 401 + challenge when signed out)
Invoke-WebRequest -UseBasicParsing -Method Post -Uri https://your-machine.your-tailnet.ts.net/mcp -ContentType "application/json" -Headers @{Accept="application/json, text/event-stream"} -Body '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"test","version":"1"}}}'

# Tests (install pytest once: venv\Scripts\python.exe -m pip install pytest)
venv\Scripts\python.exe -m pytest ..\tests -q

# Offline pipeline test on a video file
venv\Scripts\python.exe test_with_file.py "path\to\clip.mp4"

# Logs
notepad $env:USERPROFILE\reel-watcher-data\receiver.log
notepad $env:APPDATA\Claude\logs\mcp-server-reel-watcher.log
```

Claude Desktop local config (`%APPDATA%\Claude\claude_desktop_config.json`): `reel-watcher` runs
`server\venv\Scripts\python.exe server\server.py`.

Chrome: start it with `--disable-features=CalculateNativeWinOcclusion` (taskbar shortcut), otherwise
reel windows that open behind other windows never load their video.

---

## 6. Pitfalls already hit

- `pip install` without the venv's python went into the global Python and broke esphome, platformio
  and fastapi. Always use `venv\Scripts\python.exe -m pip`.
- Copying a whole zip over `server/` used to overwrite `settings.json`. It's no longer shipped.
- The Instagram player swaps `<video>` elements and resets during load. The capture logic handles this;
  keep the regression tests.
- Chrome kept running an old extension version: check `chrome://extensions` → Details → Source, and the
  version shown in `receiver.log` ("extension 0.4.6").
- MCP SDK 2.x API: `from mcp.server.mcpserver import MCPServer, Context, Image`; HTTP options go in
  `streamable_http_app(stateless_http=..., transport_security=...)`; `call_tool` returns `CallToolResult`.
- In tests, the lockout test must clear `server.mcp._auth_server_provider.failures`.
- 2026-07-28 requests need an `Mcp-Method` header matching the body.

---

## 7. Support report draft (claude.ai → Help & support, personal account)

Subject: Custom connector: OAuth approval succeeds but Claude never calls /token ("Authorization failed")

Server `https://your-machine.your-tailnet.ts.net/mcp` (MCP Python SDK 2.3, streamable HTTP, stateless,
protocols 2026-07-28 and 2025-11-25). OAuth 2.1: DCR, CIMD, PKCE S256, RFC 9207 `iss` (advertised), and
a spec-form 401 challenge with `resource_metadata` and `scope`. Claude registers (`POST /register` 201)
and opens `/authorize`; the user approves; the server redirects to
`https://claude.ai/api/mcp/auth_callback` with `code`, `state` and `iss`. Claude shows "Authorization
with Reel Watcher failed" and never calls `/token`. The official MCP Python SDK OAuth clients (1.30, and
2.3 with the 2026-07-28 validations) complete the same flow end to end. References: (request IDs removed). Please check why the token exchange isn't attempted, and clear any cached
failure state.

---

## 8. Account and security notes

- Use the **personal** Claude account for the connector, not a work organisation account.
- The connector URL contains no secret. The passcode on the approval page is the protection (5 wrong
  tries in 10 minutes locks the page). Tokens are stored only as SHA-256 fingerprints in `oauth.json`.
- Only Instagram `/reel/`, `/reels/`, `/p/` and `/tv/` links are accepted; tracking parameters are stripped.
- Captions and transcripts are untrusted web content, and tool results label them that way.
