"""Self-contained dark mobile HTML/CSS/JS UI for the DeeDee Mini App / Phone Web HUD.

Zero external CSS/UI frameworks (fast load over mobile data). Integrates natively with
Telegram Mini Apps (`telegram-web-app.js`) and falls back gracefully in regular mobile
browsers. All API requests authenticate via `Authorization: Bearer <token>` and/or
Telegram's signed `X-Telegram-Init-Data` header — zero secrets are embedded in HTML.
"""

from __future__ import annotations


def render_deedee_hud_html(assistant_name: str = "DeeDee") -> str:
    safe_name = (
        (assistant_name or "DeeDee")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover" />
<meta name="theme-color" content="#0b0f17" />
<title>{safe_name} — KABOOM Voice HUD</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {{
    --bg: #0b0f17;
    --card: #131a26;
    --card-border: rgba(255,255,255,0.08);
    --text: #eef3fb;
    --muted: #8a99b3;
    --cyan: #22d3ee;
    --emerald: #22c55e;
    --crimson: #ef4444;
    --amber: #f59e0b;
    --violet: #8b5cf6;
  }}
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
  html, body {{
    margin: 0; padding: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    min-height: 100vh; overflow-x: hidden;
  }}
  .wrap {{
    max-width: 480px; margin: 0 auto;
    padding: 14px 14px calc(18px + env(safe-area-inset-bottom));
    display: flex; flex-direction: column; gap: 12px;
  }}
  .topbar {{
    display: flex; align-items: center; justify-content: space-between;
    background: var(--card); border: 1px solid var(--card-border);
    border-radius: 16px; padding: 10px 14px;
  }}
  .brand {{ display: flex; align-items: center; gap: 10px; }}
  .dot {{
    width: 10px; height: 10px; border-radius: 50%; background: var(--emerald);
    box-shadow: 0 0 10px var(--emerald); flex-shrink: 0;
  }}
  .dot.busy {{ background: var(--amber); box-shadow: 0 0 10px var(--amber); }}
  .dot.err {{ background: var(--crimson); box-shadow: 0 0 10px var(--crimson); }}
  .title {{ font-weight: 700; font-size: 15px; letter-spacing: 0.2px; }}
  .subtitle {{ font-size: 11px; color: var(--muted); }}
  .pill {{
    border: 1px solid var(--card-border); background: rgba(255,255,255,0.04);
    color: var(--text); border-radius: 999px; padding: 7px 12px;
    font-size: 12px; font-weight: 600; cursor: pointer; display: flex; align-items: center; gap: 6px;
  }}
  .pill.active {{
    background: rgba(34,211,238,0.16); border-color: rgba(34,211,238,0.55); color: var(--cyan);
  }}
  .screen-card {{
    background: #070a10; border: 1px solid var(--card-border);
    border-radius: 16px; overflow: hidden; display: none; flex-direction: column;
  }}
  .screen-card.open {{ display: flex; }}
  .screen-head {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 8px 12px; background: rgba(255,255,255,0.03); font-size: 11px; color: var(--muted);
  }}
  .screen-img-box {{
    position: relative; width: 100%; aspect-ratio: 16 / 9; background: #05070c;
    display: flex; align-items: center; justify-content: center; overflow: hidden;
  }}
  .screen-img-box img {{
    width: 100%; height: 100%; object-fit: contain; display: block; cursor: zoom-in;
  }}
  .screen-img-box.fullscreen {{
    position: fixed; inset: 0; z-index: 999; width: 100vw; height: 100vh;
    aspect-ratio: auto; background: #000;
  }}
  .screen-img-box.fullscreen img {{ cursor: zoom-out; }}
  .screen-placeholder {{ font-size: 12px; color: var(--muted); padding: 16px; text-align: center; }}
  .screen-controls {{
    display: flex; gap: 8px; padding: 8px 10px; background: rgba(255,255,255,0.02);
  }}
  .mini-btn {{
    flex: 1; padding: 8px; border-radius: 10px; border: 1px solid var(--card-border);
    background: rgba(255,255,255,0.05); color: var(--text); font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .orb-stage {{
    background: radial-gradient(circle at 50% 45%, rgba(34,211,238,0.12), transparent 65%), var(--card);
    border: 1px solid var(--card-border); border-radius: 22px;
    padding: 22px 16px 18px; display: flex; flex-direction: column; align-items: center; gap: 14px;
  }}
  .orb-wrap {{ position: relative; width: 136px; height: 136px; display: flex; align-items: center; justify-content: center; }}
  .ring {{
    position: absolute; inset: 0; border-radius: 50%;
    border: 2px solid rgba(34,211,238,0.28); pointer-events: none; transition: transform 0.12s ease;
  }}
  .orb-wrap.listening .ring {{
    border-color: rgba(34,211,238,0.75);
    animation: pulse 1.4s ease-out infinite;
  }}
  .orb-wrap.processing .ring {{
    border-color: rgba(139,92,246,0.85);
    animation: pulse 0.9s ease-out infinite;
  }}
  @keyframes pulse {{
    0% {{ transform: scale(1); opacity: 0.9; }}
    100% {{ transform: scale(1.32); opacity: 0; }}
  }}
  .orb-btn {{
    width: 112px; height: 112px; border-radius: 50%; border: none; cursor: pointer;
    background: linear-gradient(145deg, #1b2a41, #0f1726);
    box-shadow: 0 10px 28px rgba(0,0,0,0.48), inset 0 0 0 2px rgba(34,211,238,0.45);
    color: #fff; font-size: 38px; display: flex; align-items: center; justify-content: center;
    transition: transform 0.12s ease, box-shadow 0.2s ease, background 0.2s ease;
  }}
  .orb-btn:active {{ transform: scale(0.95); }}
  .orb-wrap.listening .orb-btn {{
    background: linear-gradient(145deg, #0ea5e9, #2563eb);
    box-shadow: 0 0 36px rgba(34,211,238,0.55), inset 0 0 0 2px rgba(255,255,255,0.45);
  }}
  .orb-wrap.processing .orb-btn {{
    background: linear-gradient(145deg, #7c3aed, #4f46e5);
    box-shadow: 0 0 32px rgba(139,92,246,0.55);
  }}
  .orb-label {{ font-size: 15px; font-weight: 700; text-align: center; }}
  .orb-hint {{ font-size: 12px; color: var(--muted); text-align: center; line-height: 1.4; }}
  .meter-track {{
    width: 72%; height: 5px; border-radius: 99px; background: rgba(255,255,255,0.08); overflow: hidden;
  }}
  .meter-fill {{
    height: 100%; width: 0%; background: linear-gradient(90deg, var(--cyan), var(--emerald));
    transition: width 0.08s linear;
  }}
  .banner {{
    border-radius: 14px; padding: 12px 14px; font-size: 13px; line-height: 1.45;
    background: var(--card); border: 1px solid var(--card-border); white-space: pre-wrap;
  }}
  .banner.confirm {{
    background: rgba(245,158,11,0.12); border-color: rgba(245,158,11,0.55);
  }}
  .banner.danger {{
    background: rgba(239,68,68,0.14); border-color: rgba(239,68,68,0.6);
  }}
  .banner-actions {{ display: flex; gap: 8px; margin-top: 10px; }}
  .btn-ok {{
    flex: 1; padding: 11px; border: none; border-radius: 11px; font-weight: 700; font-size: 13px;
    background: var(--crimson); color: #fff; cursor: pointer;
  }}
  .btn-cancel {{
    flex: 1; padding: 11px; border: 1px solid var(--card-border); border-radius: 11px;
    font-weight: 700; font-size: 13px; background: rgba(255,255,255,0.08); color: var(--text); cursor: pointer;
  }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }}
  .act-btn {{
    padding: 13px 10px; border-radius: 14px; border: 1px solid var(--card-border);
    background: var(--card); color: var(--text); font-weight: 700; font-size: 13px;
    cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 7px;
  }}
  .act-btn:active {{ transform: scale(0.97); }}
  .act-btn.red {{ border-color: rgba(239,68,68,0.4); background: rgba(239,68,68,0.1); }}
  .act-btn.green {{ border-color: rgba(34,197,94,0.4); background: rgba(34,197,94,0.1); }}
  .text-row {{
    display: flex; gap: 8px; background: var(--card); border: 1px solid var(--card-border);
    border-radius: 14px; padding: 6px;
  }}
  .text-row input {{
    flex: 1; background: transparent; border: none; color: var(--text); outline: none;
    font-size: 14px; padding: 8px 10px;
  }}
  .text-row button {{
    background: var(--cyan); color: #05131a; border: none; border-radius: 10px;
    padding: 0 14px; font-weight: 700; font-size: 13px; cursor: pointer;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <div id="statusDot" class="dot"></div>
      <div>
        <div class="title" id="assistantTitle">⚡ {safe_name} HUD</div>
        <div class="subtitle" id="hostSub">Connecting...</div>
      </div>
    </div>
    <button id="liveToggleBtn" class="pill" onclick="toggleLiveScreen()">👁️ Live</button>
  </div>

  <div id="screenCard" class="screen-card">
    <div class="screen-head">
      <span id="screenMeta">Live Screen</span>
      <span id="screenClock">--:--:--</span>
    </div>
    <div id="screenImgBox" class="screen-img-box" onclick="toggleFullscreen()">
      <div id="screenPlaceholder" class="screen-placeholder">Capturing screen...</div>
      <img id="screenImg" alt="Live PC Screen" style="display:none" />
    </div>
    <div class="screen-controls">
      <button class="mini-btn" onclick="captureScreenOnce()">📸 Snap Now</button>
      <button id="pauseLiveBtn" class="mini-btn" onclick="toggleLiveScreen()">⏹️ Hide Live</button>
    </div>
  </div>

  <div id="confirmBanner" class="banner confirm" style="display:none">
    <div id="confirmText"></div>
    <div class="banner-actions">
      <button class="btn-ok" onclick="sendAction('confirm')">✅ Confirm Rest Well</button>
      <button class="btn-cancel" onclick="sendAction('cancel')">❌ Cancel</button>
    </div>
  </div>

  <div id="cancelBanner" class="banner danger" style="display:none">
    <div id="cancelText">⏳ Rest Well running / shutting down...</div>
    <div class="banner-actions">
      <button class="btn-ok" onclick="sendAction('cancel')">🛑 Cancel Shutdown</button>
    </div>
  </div>

  <div class="orb-stage">
    <div id="orbWrap" class="orb-wrap">
      <div class="ring"></div>
      <button id="orbBtn" class="orb-btn" onclick="toggleVoiceCapture()" aria-label="Talk to {safe_name}">🎤</button>
    </div>
    <div class="meter-track"><div id="meterFill" class="meter-fill"></div></div>
    <div id="orbLabel" class="orb-label">Tap once to talk to {safe_name}</div>
    <div id="orbHint" class="orb-hint">Try: "Wake up and show while doing it", "Rest well", "Preview rest well", "Cancel"</div>
  </div>

  <div id="replyBox" class="banner">Ready. Tap the mic orb above or any quick button below.</div>

  <div class="grid">
    <button class="act-btn red" onclick="sendTextCommand('rest well')">🔴 Rest Well</button>
    <button class="act-btn green" onclick="sendTextCommand('wake up')">🟢 Wake Up</button>
    <button class="act-btn" onclick="sendTextCommand('preview rest well')">🌙 Preview RW</button>
    <button class="act-btn" onclick="sendTextCommand('preview wake up')">☀️ Preview WU</button>
  </div>

  <form class="text-row" onsubmit="submitTyped(event)">
    <input id="cmdInput" type="text" placeholder="Type command for {safe_name}..." autocomplete="off" />
    <button type="submit">Send</button>
  </form>
</div>

<script>
const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
if (tg) {{
  try {{ tg.ready(); tg.expand(); }} catch (_) {{}}
}}

let authToken = "";
(function initAuth() {{
  const hash = (window.location.hash || "").replace(/^#/, "");
  const params = new URLSearchParams(hash);
  if (params.get("token")) {{
    authToken = params.get("token");
    try {{ sessionStorage.setItem("kaboom_token", authToken); }} catch (_) {{}}
    try {{ history.replaceState(null, "", window.location.pathname); }} catch (_) {{}}
  }} else {{
    try {{ authToken = sessionStorage.getItem("kaboom_token") || ""; }} catch (_) {{}}
  }}
}})();

function authHeaders(extra = {{}}) {{
  const h = Object.assign({{}}, extra);
  if (authToken) h["Authorization"] = "Bearer " + authToken;
  if (tg && tg.initData) h["X-Telegram-Init-Data"] = tg.initData;
  return h;
}}

let voiceReadyServer = false;
let assistantName = "{safe_name}";
let liveScreenOn = false;
let liveTimer = null;
let screenInFlight = false;
let lastBlobUrl = null;

// Voice capture state
let isListening = false;
let activeRecorder = null;
let activeStream = null;
let activeAudioCtx = null;
let activeSpeechRec = null;
let silenceRaf = null;
let recChunks = [];
let recordTimeout = null;

function setOrbState(state, label, hint) {{
  const wrap = document.getElementById("orbWrap");
  const btn = document.getElementById("orbBtn");
  wrap.classList.remove("listening", "processing");
  if (state === "listening") {{
    wrap.classList.add("listening");
    btn.textContent = "⏹️";
  }} else if (state === "processing") {{
    wrap.classList.add("processing");
    btn.textContent = "⏳";
  }} else {{
    btn.textContent = "🎤";
    document.getElementById("meterFill").style.width = "0%";
  }}
  if (label !== undefined) document.getElementById("orbLabel").textContent = label;
  if (hint !== undefined) document.getElementById("orbHint").textContent = hint;
}}

function setReply(text) {{
  document.getElementById("replyBox").textContent = text;
}}

function applyStatusPayload(data) {{
  if (!data) return;
  voiceReadyServer = !!data.voice_ready;
  if (data.assistant_name) {{
    assistantName = data.assistant_name;
    document.getElementById("assistantTitle").textContent = "⚡ " + assistantName + " HUD";
  }}
  const dot = document.getElementById("statusDot");
  dot.className = "dot" + (data.busy_action ? " busy" : "");
  const st = data.busy_action ? ("Running " + data.busy_action) : "Online • Ready";
  document.getElementById("hostSub").textContent = (data.hostname || "PC") + " • " + st;

  const confirmBanner = document.getElementById("confirmBanner");
  if (data.confirm_pending && !data.busy_action) {{
    document.getElementById("confirmText").textContent =
      "⚠️ Confirm KABOOM - Rest Well? Tap Confirm below or tap 🎤 and say 'confirm' / 'oo' (" +
      Math.max(0, Math.ceil(data.confirm_remaining_sec || 0)) + "s left).";
    confirmBanner.style.display = "block";
  }} else {{
    confirmBanner.style.display = "none";
  }}

  const cancelBanner = document.getElementById("cancelBanner");
  cancelBanner.style.display = (data.busy_action === "Rest Well") ? "block" : "none";

  if (data.last_reply && !isListening) {{
    setReply(data.last_reply);
  }}
  if (data.hud_live_requested === true && !liveScreenOn) {{
    setLiveScreen(true);
  }} else if (data.hud_live_requested === false && liveScreenOn) {{
    setLiveScreen(false);
  }}
}}

async function refreshStatus() {{
  try {{
    const res = await fetch("/api/status", {{ headers: authHeaders() }});
    if (res.status === 401 || res.status === 403) {{
      document.getElementById("statusDot").className = "dot err";
      document.getElementById("hostSub").textContent = "Unauthorized — reopen from Telegram";
      return;
    }}
    if (!res.ok) return;
    const data = await res.json();
    applyStatusPayload(data);
  }} catch (_) {{
    document.getElementById("statusDot").className = "dot err";
    document.getElementById("hostSub").textContent = "Reconnecting...";
  }}
}}

function setLiveScreen(enabled) {{
  liveScreenOn = !!enabled;
  const card = document.getElementById("screenCard");
  const pill = document.getElementById("liveToggleBtn");
  card.classList.toggle("open", liveScreenOn);
  pill.classList.toggle("active", liveScreenOn);
  pill.textContent = liveScreenOn ? "👁️ Live ON" : "👁️ Live";

  if (liveTimer) {{ clearInterval(liveTimer); liveTimer = null; }}
  if (liveScreenOn) {{
    captureScreenOnce();
    liveTimer = setInterval(() => {{
      if (!document.hidden && liveScreenOn) captureScreenOnce();
    }}, 1300);
  }}
}}

function toggleLiveScreen() {{
  setLiveScreen(!liveScreenOn);
}}

function toggleFullscreen() {{
  document.getElementById("screenImgBox").classList.toggle("fullscreen");
}}

async function captureScreenOnce() {{
  if (screenInFlight) return;
  screenInFlight = true;
  const placeholder = document.getElementById("screenPlaceholder");
  const img = document.getElementById("screenImg");
  try {{
    const t0 = performance.now();
    const res = await fetch("/api/screen?t=" + Date.now(), {{ headers: authHeaders() }});
    if (!res.ok) {{
      const errTxt = await res.text();
      let msg = "Screen unavailable";
      try {{ msg = JSON.parse(errTxt).error || msg; }} catch (_) {{}}
      placeholder.textContent = msg;
      placeholder.style.display = "block";
      img.style.display = "none";
      if (res.status === 423) setLiveScreen(false);
      return;
    }}
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    img.src = url;
    img.style.display = "block";
    placeholder.style.display = "none";
    if (lastBlobUrl) URL.revokeObjectURL(lastBlobUrl);
    lastBlobUrl = url;
    const ms = Math.round(performance.now() - t0);
    document.getElementById("screenMeta").textContent =
      "Live HD • " + Math.round(blob.size / 1024) + " KB (" + ms + "ms)";
    document.getElementById("screenClock").textContent = new Date().toLocaleTimeString();
  }} catch (_) {{
    placeholder.textContent = "Reconnecting screen feed...";
  }} finally {{
    screenInFlight = false;
  }}
}}

async function sendTextCommand(text) {{
  if (!text || !text.trim()) return;
  setOrbState("processing", "Sending to " + assistantName + "...", '"' + text.trim() + '"');
  try {{
    const res = await fetch("/api/command", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: JSON.stringify({{ text: text.trim() }})
    }});
    const data = await res.json();
    if (data.reply) setReply(data.reply);
    if (data.show_live === true) setLiveScreen(true);
    if (data.show_live === false) setLiveScreen(false);
    if (data.status) applyStatusPayload(data.status);
  }} catch (e) {{
    setReply("❌ Network error sending command.");
  }} finally {{
    setOrbState("idle", "Tap once to talk to " + assistantName, "Ready for next command");
  }}
}}

async function sendAction(act) {{
  await sendTextCommand(act);
}}

function submitTyped(ev) {{
  ev.preventDefault();
  const inp = document.getElementById("cmdInput");
  const val = inp.value.trim();
  if (!val) return;
  inp.value = "";
  sendTextCommand(val);
}}

function cleanupMic() {{
  isListening = false;
  if (silenceRaf) {{ cancelAnimationFrame(silenceRaf); silenceRaf = null; }}
  if (recordTimeout) {{ clearTimeout(recordTimeout); recordTimeout = null; }}
  if (activeAudioCtx) {{ try {{ activeAudioCtx.close(); }} catch (_) {{}} activeAudioCtx = null; }}
  if (activeStream) {{
    try {{ activeStream.getTracks().forEach(t => t.stop()); }} catch (_) {{}}
    activeStream = null;
  }}
  activeRecorder = null;
  activeSpeechRec = null;
}}

async function toggleVoiceCapture() {{
  if (isListening) {{
    if (activeRecorder && activeRecorder.state === "recording") {{
      activeRecorder.stop();
      return;
    }}
    if (activeSpeechRec) {{
      try {{ activeSpeechRec.stop(); }} catch (_) {{}}
      cleanupMic();
      setOrbState("idle", "Tap once to talk to " + assistantName);
      return;
    }}
    cleanupMic();
    setOrbState("idle", "Tap once to talk to " + assistantName);
    return;
  }}

  if (tg && tg.HapticFeedback) {{
    try {{ tg.HapticFeedback.impactOccurred("medium"); }} catch (_) {{}}
  }}

  // Prefer Groq Whisper server transcription when configured; else instant browser Web Speech API
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!voiceReadyServer && SpeechRec) {{
    startBrowserSpeechRecognition(SpeechRec);
    return;
  }}
  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder) {{
    await startGroqMediaRecorder();
    return;
  }}
  if (SpeechRec) {{
    startBrowserSpeechRecognition(SpeechRec);
    return;
  }}
  setReply("❌ Microphone API unavailable in this browser. Type a command below or use Telegram mic.");
}}

function startBrowserSpeechRecognition(SpeechRec) {{
  try {{
    const rec = new SpeechRec();
    activeSpeechRec = rec;
    isListening = true;
    rec.lang = "en-US";
    rec.interimResults = true;
    rec.continuous = false;
    setOrbState("listening", "Listening... (phone STT)", "Speak now — auto-sends when you pause");
    let finalText = "";
    rec.onresult = (ev) => {{
      let interim = "";
      for (let i = ev.resultIndex; i < ev.results.length; i++) {{
        const t = ev.results[i][0].transcript;
        if (ev.results[i].isFinal) finalText += t;
        else interim += t;
      }}
      const preview = (finalText || interim).trim();
      if (preview) document.getElementById("orbHint").textContent = '"' + preview + '"';
    }};
    rec.onerror = (ev) => {{
      cleanupMic();
      setOrbState("idle", "Tap once to talk to " + assistantName, "Mic error: " + ev.error);
    }};
    rec.onend = () => {{
      const spoken = finalText.trim();
      cleanupMic();
      if (spoken) sendTextCommand(spoken);
      else setOrbState("idle", "Tap once to talk to " + assistantName, "Didn't catch any speech — tap again");
    }};
    rec.start();
  }} catch (e) {{
    cleanupMic();
    setOrbState("idle", "Tap once to talk to " + assistantName, "Could not start phone STT");
  }}
}}

async function startGroqMediaRecorder() {{
  try {{
    const stream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
    activeStream = stream;
    isListening = true;
    recChunks = [];

    const mimeCandidates = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
    const pickedMime = mimeCandidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || "";
    const rec = pickedMime ? new MediaRecorder(stream, {{ mimeType: pickedMime }}) : new MediaRecorder(stream);
    activeRecorder = rec;

    rec.ondataavailable = (ev) => {{ if (ev.data && ev.data.size > 0) recChunks.push(ev.data); }};
    rec.onstop = async () => {{
      const mime = rec.mimeType || pickedMime || "audio/webm";
      const blob = new Blob(recChunks, {{ type: mime }});
      cleanupMic();
      if (blob.size < 400) {{
        setOrbState("idle", "Tap once to talk to " + assistantName, "Audio too short — tap again");
        return;
      }}
      await uploadVoiceBlob(blob, mime);
    }};

    setOrbState("listening", "Listening to you...", "Speak now — auto-stops when you finish (or tap ⏹️)");
    rec.start(250);

    // Live audio level meter + smart silence auto-stop (1.35s after speech ends)
    try {{
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const ctx = new AudioCtx();
      activeAudioCtx = ctx;
      const src = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      src.connect(analyser);
      const buf = new Uint8Array(analyser.fftSize);
      let heardSpeech = false;
      let silenceStart = 0;

      const tick = () => {{
        if (!isListening) return;
        analyser.getByteTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i++) {{
          const v = (buf[i] - 128) / 128;
          sum += v * v;
        }}
        const rms = Math.sqrt(sum / buf.length);
        const pct = Math.min(100, Math.round(rms * 420));
        document.getElementById("meterFill").style.width = pct + "%";

        const now = performance.now();
        if (rms > 0.032) {{
          heardSpeech = true;
          silenceStart = 0;
        }} else if (heardSpeech) {{
          if (!silenceStart) silenceStart = now;
          else if (now - silenceStart > 1350 && activeRecorder && activeRecorder.state === "recording") {{
            activeRecorder.stop();
            return;
          }}
        }}
        silenceRaf = requestAnimationFrame(tick);
      }};
      silenceRaf = requestAnimationFrame(tick);
    }} catch (_) {{}}

    // Safety cap: auto-stop after 15 seconds
    recordTimeout = setTimeout(() => {{
      if (activeRecorder && activeRecorder.state === "recording") activeRecorder.stop();
    }}, 15000);
  }} catch (e) {{
    cleanupMic();
    setOrbState("idle", "Tap once to talk to " + assistantName, "Mic permission denied or unavailable");
    setReply("❌ Please allow Microphone permission in your browser/Telegram to talk to " + assistantName + ".");
  }}
}}

async function uploadVoiceBlob(blob, mime) {{
  setOrbState("processing", assistantName + " is listening...", "Transcribing with Groq Whisper...");
  try {{
    const res = await fetch("/api/voice", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": mime }}),
      body: blob
    }});
    const data = await res.json();
    if (data.transcript) {{
      document.getElementById("orbHint").textContent = '🎤 "' + data.transcript + '"';
    }}
    if (data.reply) setReply(data.reply);
    if (data.show_live === true) setLiveScreen(true);
    if (data.show_live === false) setLiveScreen(false);
    if (data.status) applyStatusPayload(data.status);
  }} catch (_) {{
    setReply("❌ Network error uploading voice audio.");
  }} finally {{
    setOrbState("idle", "Tap once to talk to " + assistantName);
  }}
}}

refreshStatus();
setInterval(() => {{ if (!document.hidden) refreshStatus(); }}, 2500);
</script>
</body>
</html>
"""
