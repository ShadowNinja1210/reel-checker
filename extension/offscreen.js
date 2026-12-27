// Records the tab's audio (MV3 service workers can't use getUserMedia, so it happens here).
let recorder = null, stream = null, audioCtx = null, chunks = [];

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  if (msg.target !== "offscreen") return false;
  const job = msg.type === "start" ? start(msg.streamId)
            : msg.type === "stop" ? stop()
            : msg.type === "cancel" ? cancel()
            : Promise.reject(new Error("unknown message"));
  job.then(() => sendResponse({ ok: true }), (err) => sendResponse({ ok: false, error: String(err) }));
  return true; // keep the channel open for the async reply
});

async function cancel() {
  // Drop any recording without uploading it, and release the tab.
  if (recorder && recorder.state !== "inactive") recorder.stop();
  stream?.getTracks().forEach((t) => t.stop());
  if (audioCtx) await audioCtx.close().catch(() => {});
  recorder = stream = audioCtx = null;
  chunks = [];
}

async function start(streamId) {
  await cancel();
  stream = await navigator.mediaDevices.getUserMedia({
    audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: streamId } },
  });
  // Capturing a tab mutes it, so route the audio back to the speakers.
  audioCtx = new AudioContext();
  audioCtx.createMediaStreamSource(stream).connect(audioCtx.destination);
  chunks = [];
  recorder = new MediaRecorder(stream, { mimeType: "audio/webm" });
  recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
  recorder.start(1000);
}

async function stop() {
  if (!recorder) return;
  await new Promise((resolve) => { recorder.onstop = resolve; recorder.stop(); });
  stream.getTracks().forEach((t) => t.stop());
  await audioCtx.close();
  const blob = new Blob(chunks, { type: "audio/webm" });
  recorder = stream = audioCtx = null;
  chunks = [];
  const res = await fetch("http://127.0.0.1:8765/audio", {
    method: "POST", headers: { "X-Reel-Watcher": "1" }, body: blob,
  });
  if (!res.ok) throw new Error("audio upload failed: " + res.status);
}
