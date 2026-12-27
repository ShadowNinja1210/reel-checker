# Reel Watcher (local)

Paste an Instagram reel link into Claude and ask about it. Claude sends the link to your computer, and Chrome opens the reel in a small window and plays it once. Frames, caption and audio are captured from the video itself. A local server then builds a timestamped contact sheet, picks a few full-detail keyframes at scene changes, and transcribes the audio with Whisper. Claude gets the result back in the same reply.

All capture and processing happens on your machine. The only thing sent to Claude is the result for that one reel: roughly 1,500 tokens for the sheet, about 700 per keyframe, and the transcript text.

## Requirements

- A personal computer where you can install software. A locked-down work laptop will usually block this.
- Python 3.10+, Google Chrome (or Edge), and Claude Desktop (or another MCP client such as Cursor).

## 1. Install the server

Always use the venv's own Python, so nothing gets installed into your global Python.

Windows (PowerShell):
```powershell
cd server
python -m venv venv
venv\Scripts\python.exe -m pip install -r requirements.txt
venv\Scripts\python.exe test_with_file.py "C:\path\to\clip.mp4"
```

macOS/Linux:
```bash
cd server
python3 -m venv venv
venv/bin/python -m pip install -r requirements.txt
venv/bin/python test_with_file.py /path/to/clip.mp4
```

If pip prints "Defaulting to user installation", it is NOT using the venv. Stop and check the command.

The first transcription downloads the Whisper `small` model (about 460 MB) once. For more speed, set `WHISPER_MODEL=base`. For better Hindi or mixed-language accuracy, set it to `medium`.

**Optional sanity check without the browser:**

```bash
venv\Scripts\python.exe test_with_file.py some_clip.mp4   # Windows
```

This writes `contact_sheet.jpg`, the keyframes and the transcript to `~/reel-watcher-data/current/`.

## 2. Connect it to Claude Desktop

Open Claude Desktop → Settings → Developer → Edit Config, and add the following, using the full paths on your machine:

```json
{
  "mcpServers": {
    "reel-watcher": {
      "command": "C:\\path\\to\\reel-watcher\\server\\venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\reel-watcher\\server\\server.py"]
    }
  }
}
```

On macOS/Linux, the command is `.../server/venv/bin/python`. Restart Claude Desktop. The server and its localhost receiver start automatically with it.

## 3. Load the extension

1. Go to `chrome://extensions`.
2. Turn on **Developer mode**.
3. Click **Load unpacked** and select the `extension` folder.
4. Pin "Reel Watcher (local)".

## 4. Use it

Keep your laptop open with Chrome running, and stay logged in to Instagram in the Chrome profile where the extension is installed. Then, in Claude:

> https://www.instagram.com/reel/XXXXXXXX/ what is this reel about?

Claude calls `watch_reel`. A small window opens, plays the reel once at 2x speed (muted) and closes itself, so a 60-second reel takes about 30 seconds to watch. The server slows the recorded audio back to normal speed before transcribing, so the transcript and its timestamps match the real reel. To change the speed, edit `PLAYBACK_RATE` in `background.js` (keep it at 2 or below for good transcripts). While it plays, don't minimise or cover that window, because Chrome pauses videos it thinks you can't see.

Only Instagram `/reel/`, `/reels/`, `/p/` and `/tv/` links are accepted, and tracking parameters (`igsh`, `utm_...`) are stripped before anything opens.

**Manual mode still works.** Open a reel yourself, click the extension icon, and stay on that tab until the badge shows OK. Then ask Claude to use `get_latest_reel`.

**Extension badge:** REC means watching, … means processing, OK means ready, and ERR means it failed (hover over the icon for the reason). OFF means the local server isn't running.

The extension stops when the video actually ends or loops back to the start, not on a timer, so buffering doesn't cut off the ending. Reels longer than 2 minutes are cut at 2 minutes (`MAX_SECONDS` in `background.js`).

## Use it from your phone or claude.ai in a browser

Send a reel link from the Claude app on your phone, or from claude.ai in any browser, and your laptop watches it and sends the result back into that chat. This works whenever the laptop is on, awake and online. When it's off or asleep, Claude simply reports that the connector isn't reachable.

**Use a personal Claude account for this.** On Team and Enterprise (work) accounts, only owners can add connectors, and a personal tool that controls your laptop's browser doesn't belong on a work account anyway. Free accounts can add one custom connector, which is all this needs.

**1. Turn on remote access** (in the `server` folder):
```powershell
venv\Scripts\python.exe remote.py setup
```
Then restart the tray app. The tray menu now has **Remote access (phone / web)** ticked.

**2. Give the laptop a public HTTPS address** with Tailscale Funnel (free, one time):
1. Install Tailscale from tailscale.com/download and sign in.
2. Run `tailscale funnel --bg 8766`. If it prints a link asking you to enable HTTPS or Funnel, open it and approve, then run the command again.

This keeps working after reboots.

**3. Get your connector URL:** run `venv\Scripts\python.exe remote.py setup` again, or use the tray's **Copy connector URL**. It looks like `https://your-laptop.your-tailnet.ts.net/<long-token>/mcp`.

**4. Add it to Claude** on the web with your personal account: Settings (or Customize) → Connectors → **Add custom connector**. Name it "Reel Watcher", paste the URL, and choose **No sign-in**. The connector then appears in the Claude app on your phone as well. In a chat, make sure it's switched on (**+** → Connectors), then paste a reel link.

**Keeping it reachable:**
- In Windows power settings, stop the laptop sleeping while plugged in if you want it available while you're away. If you want it to work with the lid closed, set "When I close the lid" to **Do nothing** (while plugged in).
- If Chrome isn't running when a link arrives, Reel Watcher starts it, with the hidden-window fix applied. If the extension lives in a Chrome profile other than your default, set `chrome_profile_directory` in `settings.json` to that profile's folder name (shown at the end of **Profile Path** in `chrome://version`, for example `Profile 2`).
- A locked screen should be fine with the Chrome flag described below, but this hasn't been tested.
- If Claude says the tool timed out, ask it to "get the latest reel". The capture usually finished anyway.

**Security:**
- The connector URL contains your access token, so treat it like a password. Only someone with the exact URL can use the tools. Everything else gets "Not found", and only Instagram reel and post links are accepted.
- If the URL ever leaks, run `remote.py new-token`, restart the tray app, then remove and re-add the connector in Claude.
- To turn it all off, untick **Remote access** in the tray (or run `remote.py disable`) and run `tailscale funnel reset`.
- **Fallback if Tailscale Funnel doesn't work:** any HTTPS tunnel to port 8766 works, for example ngrok with a free static domain. Save its address with `remote.py set-url https://your-address`.

## How much of Claude's usage a reel costs

By default, Claude gets a **brief** result: the caption, a compact transcript (one timestamp per ~20 seconds of speech) and one small overview image of about 500 tokens. For a 2-minute talking reel that's roughly 1,200 tokens in total, instead of about 5,800 before. Every result states exactly how many tokens its images cost.

When Claude needs to see something specific, such as on-screen text, it calls **get_reel_frames** with the timestamps it wants (about 700 tokens per frame, up to 4 at a time). You can also ask for more detail directly: "watch this reel in full detail" uses `detail="full"` (a larger overview plus up to 5 keyframes), and "standard" sits in between.

## Faster transcripts on an NVIDIA GPU (optional)

By default, Whisper uses your NVIDIA GPU if it can and falls back to the CPU if it can't. To enable the GPU, install NVIDIA's CUDA 12 libraries into the venv (about 1.3 GB, one time):

```powershell
venv\Scripts\python.exe -m pip install nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"
```

Then restart the tray app (right-click → Quit, then start it again). After the next capture, `~/reel-watcher-data/receiver.log` should contain a line like `Transcribed 58s of audio on CUDA in 2.1s`. If it says CPU, the line above it explains why. The usual causes are an old NVIDIA driver, or the libraries landing outside the venv.

With a GPU you can afford a bigger, more accurate model, which helps a lot with Hindi and mixed-language reels. Edit `server/settings.json`:

```json
{ "whisper_model": "large-v3-turbo", "whisper_device": "auto" }
```

`large-v3-turbo` downloads about 1.6 GB once. `whisper_device` can be `auto`, `cuda` or `cpu`.

## Your settings file

`server/settings.json` holds your own settings (Whisper model, remote access, Chrome profile). It's created automatically the first time something is saved, and it's **not** included in updates, so copying new files over never resets it. `settings.example.json` shows every option with its default:

```json
{
  "whisper_model": "small",
  "whisper_device": "auto",
  "chrome_autostart": true,
  "chrome_profile_directory": "",
  "remote_access": { "enabled": false, "port": 8766, "token": "", "public_url": "" }
}
```

## Tuning (server/pipeline.py)

| Setting | Default | Effect |
|---|---|---|
| `MAX_SHEET_PIXELS` | 1,150,000 | Contact-sheet size, about 1,530 tokens |
| `KEYFRAME_LONG_EDGE` | 960 | Keyframe sharpness and cost |
| `MAX_KEYFRAMES` | 5 | Number of full-detail frames |
| `SCENE_THRESHOLD` | 18 | Lower values detect more scene changes |

## The tray icon

The receiver lives in your system tray with no console window. Its colour shows the status:

| Colour | Meaning |
|---|---|
| Grey | Idle, waiting for a capture |
| Blue | Claude sent a reel and Chrome is opening it |
| Red | Capturing |
| Amber | Processing (contact sheet and transcript) |
| Green | Ready. You also get a notification, and you can ask Claude now |
| Dark red | The last capture failed (hover over the icon for the reason) |

Right-click it for: open status page, open captures folder, open log, **Start with Windows**, and Quit.

**Start it without any window.** Run this once from PowerShell, then close PowerShell:

```powershell
cd C:\path\to\reel-watcher\server
Start-Process venv\Scripts\pythonw.exe tray.py
```

Then right-click the tray icon and tick **Start with Windows**, so you never need PowerShell for it again. If you don't see the icon, click the **^** arrow next to the clock. You can drag it out from there to keep it visible.

You don't strictly need to start it yourself: when Claude Desktop starts the MCP server, it launches the tray app automatically if it isn't already running. Only one receiver ever runs at a time.

How the pieces fit together:
- `server.py` is what Claude Desktop launches. There may be several copies, and they only read files.
- `tray.py` runs `receiver.py`, the one process the extension talks to. Its log is `~/reel-watcher-data/receiver.log`.

## Reel window opens only in the taskbar (grey page, no video)

Windows doesn't let a background app jump in front of the window you're using, so when you paste a link into Claude, the reel window can open behind Claude and only flash in the taskbar. Chrome then sees a window nobody can see, and it doesn't load the video at all.

**Permanent fix:** tell Chrome to treat covered windows as visible.

1. Fully quit Chrome: menu → Exit. If there's a Chrome icon near the clock, right-click it → Exit too.
2. Right-click the Chrome icon on your taskbar, right-click **Google Chrome** in that menu → **Properties**.
3. In **Target**, after the closing quote, add a space and then:
   `--disable-features=CalculateNativeWinOcclusion`
   It should look like this, keeping anything that was already there, such as `--profile-directory=...`:
   `"C:\Program Files\Google\Chrome\Application\chrome.exe" --disable-features=CalculateNativeWinOcclusion`
4. Click OK, and start Chrome from that taskbar icon.
5. Check `chrome://version`: the **Command Line** row should include the flag.

The trade-off: Chrome keeps drawing its windows even when they're covered, which uses slightly more CPU and battery. The flag only applies when Chrome is started from that shortcut. If Chrome gets launched another way (for example, clicking a link in another app while Chrome is closed), it won't have the flag until you restart Chrome from the shortcut.

**Quick workaround without the flag:** keep Chrome and Claude side by side (Win+Left / Win+Right), so the reel window has visible space to open into.

## Tests

To check nothing broke after changing something:
```powershell
venv\Scripts\python.exe -m pip install pytest
venv\Scripts\python.exe -m pytest ..\tests -q
```
The tests use their own temporary folder and port, so they never touch your captures or the running tray app.

## Troubleshooting

- **Claude says "Chrome didn't pick up the job":** Chrome isn't open, or the extension is disabled or out of date. Check `chrome://extensions` (it should say 0.3.0) and click reload.
- **"Chrome kept the reel window hidden":** See the section above.
- **"Instagram showed a login page":** Log in to Instagram in the Chrome profile where the extension is installed.
- **"No video appeared on the page":** The reel is probably deleted, private, or not a video post.
- **Transcript is empty but the reel has speech:** Chrome may not be passing muted audio to the recorder on your machine. Tell me and I'll add a fallback.
- **Badge shows OFF:** The receiver isn't running. Start the tray app (see above), or open Claude Desktop, which starts it.
- **Badge shows ERR:** Hover over the extension icon to see the reason. For full details, open `chrome://extensions`, find Reel Watcher, and click "service worker". A failed capture now cleans up after itself, so you can simply click again.
- **No transcript:** The reel was muted, or faster-whisper isn't installed in the venv the config points to.
- **Check server state:** Open `http://localhost:8765/status` in a browser.

## Notes and limits

- Instagram's terms prohibit automated collection. This tool captures one reel at a time while you watch, but don't loop it over many reels, and test it with a secondary account.
- Captions and transcripts are web content. Treat them as untrusted, because a caption could contain text aimed at manipulating an AI. The tool labels them that way for Claude.
- The receiver only listens on `127.0.0.1` and rejects requests without the extension's header. This means other websites can't push data into it.
