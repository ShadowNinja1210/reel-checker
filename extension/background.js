// Reel Watcher v0.3
// Two ways to capture a reel:
//   1. Paste a link in Claude: Claude's watch_reel tool queues a job, this extension picks it up,
//      opens the reel in a small window, watches it once and closes the window.
//   2. Click the toolbar icon while a reel is open in the current tab.
// Frames, caption and audio go only to http://127.0.0.1:8765 (your own machine).

const SERVER = "http://127.0.0.1:8765";
const HEADERS = { "X-Reel-Watcher": "1" };
const MAX_SECONDS = 120;      // longest reel we'll watch
const PLAYBACK_RATE = 2;      // play faster; the server slows the audio back down before transcribing
const FRAME_EDGE = 960;       // frames are scaled so the long side is at most this
const STALL_MS = 15000;       // no playback progress for this long = give up
const SETTLE_MS = 500;        // short pause before taking over the player
const STABLE_MS = 2000;       // the same <video> element must be in place this long before we start
const LOOP_WINDOW = 2.5;      // a jump back within this many seconds of the end counts as a loop
const REEL_URL = /^https:\/\/www\.instagram\.com\/(reel|p|tv)\/[A-Za-z0-9_-]+\/$/;
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let busy = false;

// ---------------- Job polling (Claude -> Chrome) ----------------
// Any extension API call keeps the service worker awake, so this loop runs as long as
// Chrome is open. The alarm restarts it if Chrome ever puts the worker to sleep anyway.

let polling = false;
async function pollLoop() {
  if (polling) return;
  polling = true;
  try {
    for (;;) {
      await chrome.runtime.getPlatformInfo();
      let delay = 1000;
      if (!busy) {
        try {
          const res = await fetch(SERVER + "/job", { headers: HEADERS });
          const { job } = await res.json();
          if (job) runJob(job);
        } catch {
          delay = 5000; // receiver not running; check less often
        }
      }
      await sleep(delay);
    }
  } finally {
    polling = false;
  }
}

chrome.alarms.create("reel-watcher-keepalive", { periodInMinutes: 0.5 });
chrome.alarms.onAlarm.addListener(() => pollLoop());
chrome.runtime.onStartup.addListener(() => pollLoop());
chrome.runtime.onInstalled.addListener(() => pollLoop());
pollLoop();

async function runJob(job) {
  if (busy) return;
  busy = true;
  let win = null;
  try {
    if (!REEL_URL.test(job.url)) throw new Error("Refused a link that isn't an Instagram reel or post");
    await setBadge("REC", "#c62828", "Watching a reel for Claude…");
    win = await chrome.windows.create({ url: job.url, type: "popup", width: 460, height: 860, focused: true, state: "normal" });
    // Ask again to come to the front; Windows may still only flash it in the taskbar.
    await chrome.windows.update(win.id, { focused: true, drawAttention: true }).catch(() => {});
    const tabId = win.tabs[0].id;
    await waitForVideo(tabId, 30000);
    await capture(tabId, job.url, job.id);
    await chrome.windows.remove(win.id).catch(() => {});
    win = null;
    await waitUntilProcessed();
  } catch (err) {
    await fail(err, job.id);
  } finally {
    if (win) await chrome.windows.remove(win.id).catch(() => {});
    busy = false;
  }
}

async function waitForVideo(tabId, timeoutMs) {
  const until = Date.now() + timeoutMs;
  let last = null;
  let hiddenSince = null;
  while (Date.now() < until) {
    try {
      const [{ result }] = await chrome.scripting.executeScript({ target: { tabId }, func: pageState });
      last = result;
      if (last?.video && last.stableMs >= STABLE_MS) return;
      if (last?.login) throw new Error("Instagram showed a login page. Log in to Instagram in this Chrome profile, then try again");
      // Chrome won't load video in a window it thinks nobody can see (e.g. it opened behind Claude).
      if (last?.hidden) {
        hiddenSince ??= Date.now();
        if (Date.now() - hiddenSince > 8000) throw new Error(HIDDEN_HELP);
      } else {
        hiddenSince = null;
      }
    } catch (err) {
      if (err?.message === HIDDEN_HELP || err?.message?.startsWith("Instagram showed")) throw err;
      // otherwise the page is still loading
    }
    await sleep(500);
  }
  throw new Error(last?.hidden
    ? HIDDEN_HELP
    : "No video appeared on the page. The reel may be deleted, private, or not a video post");
}

const HIDDEN_HELP =
  "Chrome kept the reel window hidden (it opened behind other windows or only in the taskbar), " +
  "so it never loaded the video. Fix: see 'Reel window opens only in the taskbar' in the README";

// ---------------- Manual capture (toolbar icon) ----------------

chrome.action.onClicked.addListener(async (tab) => {
  if (busy) return;
  busy = true;
  try {
    await checkServer();
    await setBadge("REC", "#c62828", "Capturing… stay on this tab");
    await capture(tab.id, tab.url, null);
    await waitUntilProcessed();
  } catch (err) {
    await fail(err, null);
  } finally {
    busy = false;
  }
});

// ---------------- Shared capture logic ----------------

async function capture(tabId, url, jobId) {
  // Give Instagram's player a moment to finish its own setup (it can restart the video
  // right after loading, which used to cut captures short).
  await sleep(SETTLE_MS);
  const info = await inPage(tabId, prepareVideo);
  if (!info) throw new Error("No visible video found on this page");
  const meta = JSON.stringify({ url, caption: info.caption, duration: info.duration, job: jobId, playback_rate: PLAYBACK_RATE,
    extension: chrome.runtime.getManifest().version });
  await post("/start", meta);

  let audio = await inPage(tabId, startAudio, [PLAYBACK_RATE]);
  if (!audio?.ok) console.warn("Reel Watcher: no audio, frames only:", audio?.error);

  // Follow the video's own clock, not a timer.
  let started = Date.now();
  let lastT = null;
  let lastProgress = Date.now();
  let restarts = 0;
  let stopReason = "unknown";
  try {
    for (;;) {
      const tick = Date.now();
      const f = await inPage(tabId, grabFrame, [FRAME_EDGE, PLAYBACK_RATE]);
      if (!f) throw new Error("The video disappeared from the page");
      if (f.error) throw new Error(f.error);
      const dur = Number.isFinite(f.dur) && f.dur > 0 ? f.dur : null;

      const jumpedBack = lastT !== null && f.t + 0.5 < lastT;
      // A new <video> element starts at 0 with no duration, which looks like a loop. Check for
      // a swap first, and only accept a loop near the known end (or after real progress).
      const looped = jumpedBack && !f.switched && (dur ? lastT >= dur - LOOP_WINDOW : lastT >= 5);
      if (looped) { stopReason = "looped at end"; break; }
      if (jumpedBack || f.switched) {
        // Instagram restarted the video or replaced the <video> element (which would leave the
        // audio recorder attached to a dead element): start over cleanly on the current one.
        if (++restarts > 3) throw new Error("Instagram's player kept restarting the video, so the reel couldn't be captured in one pass");
        console.warn(`Reel Watcher: ${f.switched ? "video element replaced" : `jumped back to ${f.t.toFixed(1)}s`}; restarting capture`);
        await inPage(tabId, stopAudio).catch(() => {});
        await inPage(tabId, prepareVideo);
        await post("/start", meta);
        audio = await inPage(tabId, startAudio, [PLAYBACK_RATE]);
        started = Date.now();
        lastT = null;
        lastProgress = Date.now();
        continue;
      }
      if (lastT === null || f.t > lastT + 0.05) lastProgress = Date.now();
      if (Date.now() - lastProgress > STALL_MS) {
        throw new Error("The video stopped playing. Keep the reel window visible (not minimised or covered) until it finishes");
      }
      if (f.img) {
        const blob = await (await fetch(f.img)).blob();
        await post("/frame", blob, { t: f.t.toFixed(2) });
      }
      lastT = f.t;

      if (f.ended) { stopReason = "video ended"; break; }
      if (dur && f.t >= dur - 0.3) { stopReason = "reached the end"; break; }
      if (f.t >= MAX_SECONDS) { stopReason = `reached the ${MAX_SECONDS}s limit`; break; }
      const cap = (dur ? Math.min(dur, MAX_SECONDS) : MAX_SECONDS) / PLAYBACK_RATE + 20;
      if ((Date.now() - started) / 1000 > cap) { stopReason = "safety time limit"; break; }

      // one frame per second of *video* time
      await sleep(Math.max(0, 1000 / PLAYBACK_RATE - (Date.now() - tick)));
    }
  } catch (err) {
    await inPage(tabId, stopAudio).catch(() => {});
    throw err;
  }

  const audioData = await inPage(tabId, stopAudio).catch(() => null);
  const parts = audioData?.parts || [];
  for (let i = 0; i < parts.length; i++) {
    await post("/audio", await (await fetch(parts[i])).blob(), { part: i });
  }
  await post("/finish", JSON.stringify({
    stop_reason: stopReason, last_t: lastT, restarts, audio_segments: audioData?.segments ?? 0,
  }));
}

// After /finish, keep the badge honest: "…" while processing, OK only once it's really ready.
async function waitUntilProcessed() {
  await setBadge("…", "#b26a00", "Processing frames and transcript…");
  const until = Date.now() + 10 * 60 * 1000;
  while (Date.now() < until) {
    await sleep(1000);
    try {
      const st = await (await fetch(SERVER + "/status")).json();
      if (st.status === "ready") return setBadge("OK", "#2e7d32", "Reel ready. Claude can see it now");
      if (st.status === "error") throw new Error(st.error || "Processing failed");
    } catch (err) {
      if (err instanceof TypeError) throw new Error("Lost connection to the local server while processing");
      throw err;
    }
  }
  throw new Error("Processing took longer than 10 minutes");
}

// ---------------- Helpers ----------------

async function setBadge(text, color, title) {
  await chrome.action.setBadgeBackgroundColor({ color });
  await chrome.action.setBadgeText({ text });
  if (title) await chrome.action.setTitle({ title: "Reel Watcher: " + title });
}

async function fail(err, jobId) {
  const reason = String(err?.message || err);
  console.error("Reel Watcher:", reason);
  await setBadge("ERR", "#c62828", reason);
  try { await post("/abort", JSON.stringify({ reason, job: jobId })); } catch {}
}

async function checkServer() {
  try {
    const res = await fetch(SERVER + "/status");
    if (!res.ok) throw new Error(String(res.status));
  } catch {
    await setBadge("OFF", "#c62828", "Local server isn't running");
    throw new Error("Local server isn't running. Start the tray app or open Claude Desktop");
  }
}

async function post(path, body, params) {
  const url = SERVER + path + (params ? "?" + new URLSearchParams(params) : "");
  let res;
  try {
    res = await fetch(url, { method: "POST", headers: HEADERS, body });
  } catch {
    throw new Error(`Lost connection to the local server during ${path}`);
  }
  if (!res.ok) throw new Error(`${path} failed: ${res.status} ${await res.text()}`);
}

async function inPage(tabId, func, args = []) {
  let results;
  try {
    results = await chrome.scripting.executeScript({ target: { tabId }, func, args });
  } catch {
    throw new Error("The reel tab was closed or navigated away during capture");
  }
  return results?.[0]?.result;
}

// ---------------- These run inside the page (each must be self-contained) ----------------
// They run in the extension's isolated world, so Instagram's own scripts can't see them.

function pageState() {
  const main = [...document.querySelectorAll("video")]
    .map((v) => ({ v, r: v.getBoundingClientRect() }))
    .filter(({ r }) => r.width > 100 && r.height > 100)
    .sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height)[0]?.v;
  const ready = !!main && main.readyState >= 2 && Number.isFinite(main.duration) && main.duration > 0;
  // Remember which element we saw (in the extension's isolated world, invisible to the page).
  const seen = globalThis.__reelWatcherSeen;
  if (!ready) globalThis.__reelWatcherSeen = null;
  else if (!seen || seen.video !== main) globalThis.__reelWatcherSeen = { video: main, since: Date.now() };
  const stableMs = ready ? Date.now() - globalThis.__reelWatcherSeen.since : 0;
  const login = location.pathname.startsWith("/accounts/login") ||
    (!main && !!document.querySelector('input[name="username"]'));
  return { video: ready, stableMs, login, hidden: document.visibilityState === "hidden" };
}

function prepareVideo() {
  const video = [...document.querySelectorAll("video")]
    .map((v) => ({ v, r: v.getBoundingClientRect() }))
    .filter(({ r }) => r.width > 100 && r.height > 100 && r.bottom > 0 && r.top < innerHeight)
    .sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height)[0]?.v;
  if (!video) return null;
  video.loop = false;
  video.pause();
  video.currentTime = 0;
  const meta = (n) => document.querySelector(`meta[property="${n}"], meta[name="${n}"]`)?.content;
  return { duration: video.duration, caption: meta("og:description") || meta("description") || document.title };
}

async function startAudio(rate) {
  const video = [...document.querySelectorAll("video")]
    .map((v) => ({ v, r: v.getBoundingClientRect() }))
    .filter(({ r }) => r.width > 100 && r.height > 100 && r.bottom > 0 && r.top < innerHeight)
    .sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height)[0]?.v;
  if (!video) return { ok: false, error: "no video" };
  // Muted playback is always allowed to start without a click. Recording via captureStream
  // takes the sound from the video itself, so the reel stays silent on your speakers.
  video.muted = true;
  video.preservesPitch = true;   // faster, but same pitch, so it can be slowed back cleanly
  video.playbackRate = rate;
  try { await video.play(); } catch {}
  // Wait until the video is really moving, so we don't record Instagram's loading phase...
  const t0 = video.currentTime;
  for (let i = 0; i < 50 && video.currentTime < t0 + 0.1; i++) await new Promise((r) => setTimeout(r, 100));
  // ...then rewind to the very start, so the recording includes the first word.
  video.pause();
  video.currentTime = 0;
  await new Promise((r) => { video.addEventListener("seeked", r, { once: true }); setTimeout(r, 1500); });
  if (!video.captureStream) { video.play().catch(() => {}); return { ok: false, error: "captureStream not supported" }; }
  try {
    const stream = video.captureStream();
    const state = { stream, segments: [], video };
    // If Instagram swaps the video's source, the browser ends the audio track and adds a new
    // one. Record every audio track that appears, one segment each; the server joins them.
    const record = (track) => {
      if (track.kind !== "audio" || state.segments.some((seg) => seg.track === track)) return;
      state.segments.forEach((seg) => { if (seg.rec.state !== "inactive") seg.rec.stop(); });
      const seg = { track, chunks: [], rec: new MediaRecorder(new MediaStream([track]), { mimeType: "audio/webm" }) };
      seg.rec.ondataavailable = (e) => { if (e.data.size) seg.chunks.push(e.data); };
      track.addEventListener("ended", () => { if (seg.rec.state !== "inactive") seg.rec.stop(); });
      seg.rec.start(1000);
      state.segments.push(seg);
    };
    stream.addEventListener("addtrack", (e) => record(e.track));
    stream.getAudioTracks().forEach(record);
    for (let i = 0; i < 20 && !state.segments.length; i++) await new Promise((r) => setTimeout(r, 100));
    globalThis.__reelWatcherAudio = state;
    try { await video.play(); } catch {}   // recording is running; now play from 0
    return state.segments.length ? { ok: true } : { ok: false, error: "no audio track yet" };
  } catch (e) {
    video.play().catch(() => {});
    return { ok: false, error: String(e) };
  }
}

function grabFrame(edge, rate) {
  const video = [...document.querySelectorAll("video")]
    .map((v) => ({ v, r: v.getBoundingClientRect() }))
    .filter(({ r }) => r.width > 100 && r.height > 100 && r.bottom > 0 && r.top < innerHeight)
    .sort((a, b) => b.r.width * b.r.height - a.r.width * a.r.height)[0]?.v;
  if (!video) return null;
  if (video.playbackRate !== rate) video.playbackRate = rate;   // Instagram's player may reset it
  if (video.paused && !video.ended) video.play().catch(() => {});
  let img = null;
  if (video.videoWidth) {
    const scale = Math.min(1, edge / Math.max(video.videoWidth, video.videoHeight));
    const canvas = document.createElement("canvas");
    canvas.width = Math.round(video.videoWidth * scale);
    canvas.height = Math.round(video.videoHeight * scale);
    canvas.getContext("2d").drawImage(video, 0, 0, canvas.width, canvas.height);
    try {
      img = canvas.toDataURL("image/jpeg", 0.85);
    } catch (e) {
      return { error: `This video blocks frame capture (${e.name})` };
    }
  }
  const rec = globalThis.__reelWatcherAudio;
  const switched = !!(rec && (rec.video !== video || !rec.video.isConnected));
  return { t: video.currentTime, dur: video.duration, ended: video.ended, img, switched };
}

async function stopAudio() {
  const s = globalThis.__reelWatcherAudio;
  globalThis.__reelWatcherAudio = null;
  if (!s) return null;
  await Promise.all(s.segments.map((seg) => seg.rec.state === "inactive" ? null
    : new Promise((r) => { seg.rec.onstop = r; seg.rec.stop(); })));
  s.stream.getTracks().forEach((t) => t.stop());
  const toDataUrl = (blob) => new Promise((resolve) => {
    const fr = new FileReader();
    fr.onload = () => resolve(fr.result);
    fr.onerror = () => resolve(null);
    fr.readAsDataURL(blob);
  });
  const parts = [];
  for (const seg of s.segments) {
    if (seg.chunks.length) parts.push(await toDataUrl(new Blob(seg.chunks, { type: "audio/webm" })));
  }
  return { parts: parts.filter(Boolean), segments: s.segments.length };
}
