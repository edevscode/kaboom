"""Self-contained dark mobile HTML/CSS/JS UI for the DeeDee Two-Way Voice Assistant HUD.

Features:
- Continuous hands-free conversation loop: attempts to auto-start listening immediately on
  open (or unlocks on first tap if mobile browser requires a gesture), speaks DeeDee's
  responses aloud via Web Speech Synthesis (`speechSynthesis`) with echo-safe mic pausing,
  and automatically resumes listening right after DeeDee finishes speaking!
- Live two-way chat transcript feed (User + DeeDee bubbles).
- Built-in smooth HD Live Screen monitor card (toggleable or auto-enabled via "show while
  doing it").
- All `/api/*` requests strictly authenticate via `Authorization: Bearer <token>` and/or
  Telegram's signed `X-Telegram-Init-Data` header — zero secrets embedded in HTML.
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
<title>{safe_name} — Voice Assistant HUD</title>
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
    padding: 12px 12px calc(16px + env(safe-area-inset-bottom));
    display: flex; flex-direction: column; gap: 10px;
  }}
  .topbar {{
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
    background: var(--card); border: 1px solid var(--card-border);
    border-radius: 16px; padding: 9px 12px;
  }}
  .brand {{ display: flex; align-items: center; gap: 9px; min-width: 0; }}
  .dot {{
    width: 10px; height: 10px; border-radius: 50%; background: var(--emerald);
    box-shadow: 0 0 10px var(--emerald); flex-shrink: 0;
  }}
  .dot.busy {{ background: var(--amber); box-shadow: 0 0 10px var(--amber); }}
  .dot.err {{ background: var(--crimson); box-shadow: 0 0 10px var(--crimson); }}
  .title {{ font-weight: 700; font-size: 14px; white-space: nowrap; }}
  .subtitle {{ font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .pills {{ display: flex; gap: 6px; flex-shrink: 0; }}
  .pill {{
    border: 1px solid var(--card-border); background: rgba(255,255,255,0.04);
    color: var(--text); border-radius: 999px; padding: 6px 9px;
    font-size: 11px; font-weight: 600; cursor: pointer;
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
    padding: 7px 12px; background: rgba(255,255,255,0.03); font-size: 11px; color: var(--muted);
  }}
  .screen-img-box {{
    position: relative; width: 100%; aspect-ratio: 16 / 9; background: #05070c;
    display: flex; align-items: center; justify-content: center; overflow: hidden;
  }}
  .screen-img-box img {{ width: 100%; height: 100%; object-fit: contain; display: block; cursor: zoom-in; }}
  .screen-img-box.fullscreen {{
    position: fixed; inset: 0; z-index: 999; width: 100vw; height: 100vh;
    aspect-ratio: auto; background: #000;
  }}
  .screen-img-box.fullscreen img {{ cursor: zoom-out; }}
  .screen-placeholder {{ font-size: 12px; color: var(--muted); padding: 14px; text-align: center; }}
  .screen-controls {{ display: flex; gap: 8px; padding: 7px 10px; background: rgba(255,255,255,0.02); }}
  .mini-btn {{
    flex: 1; padding: 7px; border-radius: 10px; border: 1px solid var(--card-border);
    background: rgba(255,255,255,0.05); color: var(--text); font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .chat-feed {{
    background: var(--card); border: 1px solid var(--card-border); border-radius: 16px;
    padding: 10px; min-height: 116px; max-height: 210px; overflow-y: auto;
    display: flex; flex-direction: column; gap: 8px;
  }}
  .bubble {{
    max-width: 88%; padding: 9px 12px; border-radius: 14px; font-size: 13px;
    line-height: 1.4; white-space: pre-wrap; word-break: break-word;
  }}
  .bubble.assistant {{
    align-self: flex-start; background: rgba(139,92,246,0.14);
    border: 1px solid rgba(139,92,246,0.32); color: var(--text);
  }}
  .bubble.user {{
    align-self: flex-end; background: rgba(34,211,238,0.16);
    border: 1px solid rgba(34,211,238,0.38); color: #e8fcff;
  }}
  .bubble .who {{ font-size: 10px; font-weight: 700; opacity: 0.7; margin-bottom: 2px; text-transform: uppercase; letter-spacing: 0.4px; }}
  .orb-stage {{
    background: radial-gradient(circle at 50% 42%, rgba(34,211,238,0.12), transparent 65%), var(--card);
    border: 1px solid var(--card-border); border-radius: 20px;
    padding: 16px 14px 14px; display: flex; flex-direction: column; align-items: center; gap: 10px;
  }}
  .orb-wrap {{ position: relative; width: 118px; height: 118px; display: flex; align-items: center; justify-content: center; }}
  .ring {{
    position: absolute; inset: 0; border-radius: 50%;
    border: 2px solid rgba(34,211,238,0.28); pointer-events: none;
  }}
  .orb-wrap.listening .ring {{
    border-color: rgba(34,211,238,0.8); animation: pulse 1.3s ease-out infinite;
  }}
  .orb-wrap.speaking .ring {{
    border-color: rgba(34,197,94,0.85); animation: pulse 1.0s ease-out infinite;
  }}
  .orb-wrap.processing .ring {{
    border-color: rgba(139,92,246,0.85); animation: pulse 0.9s ease-out infinite;
  }}
  @keyframes pulse {{
    0% {{ transform: scale(1); opacity: 0.9; }}
    100% {{ transform: scale(1.3); opacity: 0; }}
  }}
  .orb-btn {{
    width: 96px; height: 96px; border-radius: 50%; border: none; cursor: pointer;
    background: linear-gradient(145deg, #1b2a41, #0f1726);
    box-shadow: 0 10px 26px rgba(0,0,0,0.48), inset 0 0 0 2px rgba(34,211,238,0.45);
    color: #fff; font-size: 34px; display: flex; align-items: center; justify-content: center;
    transition: transform 0.12s ease, box-shadow 0.2s ease, background 0.2s ease;
  }}
  .orb-btn:active {{ transform: scale(0.95); }}
  .orb-wrap.listening .orb-btn {{
    background: linear-gradient(145deg, #0ea5e9, #2563eb);
    box-shadow: 0 0 34px rgba(34,211,238,0.55), inset 0 0 0 2px rgba(255,255,255,0.45);
  }}
  .orb-wrap.speaking .orb-btn {{
    background: linear-gradient(145deg, #16a34a, #059669);
    box-shadow: 0 0 32px rgba(34,197,94,0.55), inset 0 0 0 2px rgba(255,255,255,0.4);
  }}
  .orb-wrap.processing .orb-btn {{
    background: linear-gradient(145deg, #7c3aed, #4f46e5);
    box-shadow: 0 0 30px rgba(139,92,246,0.55);
  }}
  .orb-label {{ font-size: 14px; font-weight: 700; text-align: center; }}
  .orb-hint {{ font-size: 11px; color: var(--muted); text-align: center; line-height: 1.35; }}
  .meter-track {{ width: 70%; height: 4px; border-radius: 99px; background: rgba(255,255,255,0.08); overflow: hidden; }}
  .meter-fill {{ height: 100%; width: 0%; background: linear-gradient(90deg, var(--cyan), var(--emerald)); transition: width 0.08s linear; }}
  .banner {{
    border-radius: 14px; padding: 11px 13px; font-size: 13px; line-height: 1.4;
    background: var(--card); border: 1px solid var(--card-border); white-space: pre-wrap;
  }}
  .banner.confirm {{ background: rgba(245,158,11,0.12); border-color: rgba(245,158,11,0.55); }}
  .banner.danger {{ background: rgba(239,68,68,0.14); border-color: rgba(239,68,68,0.6); }}
  .banner-actions {{ display: flex; gap: 8px; margin-top: 9px; }}
  .btn-ok {{
    flex: 1; padding: 10px; border: none; border-radius: 10px; font-weight: 700; font-size: 13px;
    background: var(--crimson); color: #fff; cursor: pointer;
  }}
  .btn-cancel {{
    flex: 1; padding: 10px; border: 1px solid var(--card-border); border-radius: 10px;
    font-weight: 700; font-size: 13px; background: rgba(255,255,255,0.08); color: var(--text); cursor: pointer;
  }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }}
  .act-btn {{
    padding: 11px 8px; border-radius: 12px; border: 1px solid var(--card-border);
    background: var(--card); color: var(--text); font-weight: 700; font-size: 12px;
    cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 6px;
  }}
  .act-btn:active {{ transform: scale(0.97); }}
  .act-btn.red {{ border-color: rgba(239,68,68,0.4); background: rgba(239,68,68,0.1); }}
  .act-btn.green {{ border-color: rgba(34,197,94,0.4); background: rgba(34,197,94,0.1); }}
  .text-row {{
    display: flex; gap: 8px; background: var(--card); border: 1px solid var(--card-border);
    border-radius: 13px; padding: 5px;
  }}
  .text-row input {{
    flex: 1; background: transparent; border: none; color: var(--text); outline: none;
    font-size: 13px; padding: 7px 9px;
  }}
  .text-row button {{
    background: var(--cyan); color: #05131a; border: none; border-radius: 9px;
    padding: 0 13px; font-weight: 700; font-size: 12px; cursor: pointer;
  }}
</style>
</head>
<body>
<div class="wrap">
  <div class="topbar">
    <div class="brand">
      <div id="statusDot" class="dot"></div>
      <div style="min-width:0">
        <div class="title" id="assistantTitle">⚡ {safe_name}</div>
        <div class="subtitle" id="hostSub">Connecting...</div>
      </div>
    </div>
    <div class="pills">
      <button id="ttsToggleBtn" class="pill active" onclick="toggleTTS()" title="Toggle DeeDee voice reply">🔊</button>
      <button id="autoToggleBtn" class="pill active" onclick="toggleAutoLoop()" title="Continuous hands-free conversation">🔄 Auto</button>
      <button id="liveToggleBtn" class="pill" onclick="toggleLiveScreen()" title="Live PC Screen">👁️ Live</button>
    </div>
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
      <button class="mini-btn" onclick="captureScreenOnce()">📸 Snap</button>
      <button class="mini-btn" onclick="toggleLiveScreen()">⏹️ Hide</button>
    </div>
  </div>

  <div id="confirmBanner" class="banner confirm" style="display:none">
    <div id="confirmText"></div>
    <div class="banner-actions">
      <button class="btn-ok" onclick="sendTextCommand('confirm')">✅ Confirm Rest Well</button>
      <button class="btn-cancel" onclick="sendTextCommand('cancel')">❌ Cancel</button>
    </div>
  </div>

  <div id="cancelBanner" class="banner danger" style="display:none">
    <div>⏳ Rest Well is running...</div>
    <div class="banner-actions">
      <button class="btn-ok" onclick="sendTextCommand('cancel')">🛑 Cancel Shutdown</button>
    </div>
  </div>

  <div id="chatFeed" class="chat-feed"></div>

  <div class="orb-stage">
    <div id="orbWrap" class="orb-wrap">
      <div class="ring"></div>
      <button id="orbBtn" class="orb-btn" onclick="onOrbClick()" aria-label="Talk to {safe_name}">🎤</button>
    </div>
    <div class="meter-track"><div id="meterFill" class="meter-fill"></div></div>
    <div id="orbLabel" class="orb-label">Waking {safe_name}...</div>
    <div id="orbHint" class="orb-hint">Try: "DeeDee" • "Open another Antigravity window" • "Open project folder trackqa"</div>
  </div>

  <div class="grid">
    <button class="act-btn red" onclick="sendTextCommand('rest well')">🔴 Rest Well</button>
    <button class="act-btn green" onclick="sendTextCommand('wake up')">🟢 Wake Up</button>
    <button class="act-btn" onclick="sendTextCommand('open another antigravity window')">🚀 New Antigravity</button>
    <button class="act-btn" onclick="sendTextCommand('preview rest well')">🌙 Preview RW</button>
  </div>

  <form class="text-row" onsubmit="submitTyped(event)">
    <input id="cmdInput" type="text" placeholder="Or type to {safe_name}..." autocomplete="off" />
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
let ttsEnabled = true;
let autoLoopEnabled = true;
let liveScreenOn = false;
let liveTimer = null;
let screenInFlight = false;
let lastBlobUrl = null;
let greetedOnce = false;

// Voice & speech state
let isListening = false;
let isSpeaking = false;
let isProcessing = false;
let activeRecorder = null;
let activeStream = null;
let activeAudioCtx = null;
let activeSpeechRec = null;
let silenceRaf = null;
let recChunks = [];
let recordTimeout = null;
let resumeTimer = null;

function addBubble(role, text) {{
  if (!text || !text.trim()) return;
  const feed = document.getElementById("chatFeed");
  const div = document.createElement("div");
  div.className = "bubble " + role;
  const who = document.createElement("div");
  who.className = "who";
  who.textContent = role === "user" ? "You" : assistantName;
  const body = document.createElement("div");
  body.textContent = text.trim();
  div.appendChild(who);
  div.appendChild(body);
  feed.appendChild(div);
  while (feed.children.length > 24) feed.removeChild(feed.firstChild);
  feed.scrollTop = feed.scrollHeight;
}}

function setOrbState(state, label, hint) {{
  const wrap = document.getElementById("orbWrap");
  const btn = document.getElementById("orbBtn");
  wrap.classList.remove("listening", "speaking", "processing");
  if (state === "listening") {{
    wrap.classList.add("listening");
    btn.textContent = "🎙️";
  }} else if (state === "speaking") {{
    wrap.classList.add("speaking");
    btn.textContent = "🔊";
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

function toggleTTS() {{
  ttsEnabled = !ttsEnabled;
  const btn = document.getElementById("ttsToggleBtn");
  btn.classList.toggle("active", ttsEnabled);
  btn.textContent = ttsEnabled ? "🔊" : "🔇";
  if (!ttsEnabled && window.speechSynthesis) {{
    try {{ window.speechSynthesis.cancel(); }} catch (_) {{}}
    isSpeaking = false;
  }}
}}

function toggleAutoLoop() {{
  autoLoopEnabled = !autoLoopEnabled;
  const btn = document.getElementById("autoToggleBtn");
  btn.classList.toggle("active", autoLoopEnabled);
  btn.textContent = autoLoopEnabled ? "🔄 Auto" : "⏸️ Manual";
  if (!autoLoopEnabled && resumeTimer) {{ clearTimeout(resumeTimer); resumeTimer = null; }}
}}

function pickPreferredVoice() {{
  if (!window.speechSynthesis) return null;
  const voices = window.speechSynthesis.getVoices() || [];
  if (!voices.length) return null;
  const preferred = [
    v => /google us english/i.test(v.name),
    v => /samantha|aria|zira|jenny|ava|nova|natural/i.test(v.name) && /^en/i.test(v.lang),
    v => /^en[-_]us/i.test(v.lang),
    v => /^en/i.test(v.lang),
  ];
  for (const fn of preferred) {{
    const match = voices.find(fn);
    if (match) return match;
  }}
  return voices[0];
}}

function speakReply(text, shouldResumeAfter) {{
  const clean = (text || "").replace(/[\\u{{1F300}}-\\u{{1FAFF}}]/gu, "").trim();
  if (!ttsEnabled || !clean || !window.speechSynthesis) {{
    if (shouldResumeAfter && autoLoopEnabled) scheduleAutoListen(400);
    else setOrbState("idle", "Tap to talk to " + assistantName, "Ready");
    return;
  }}

  // Always pause mic before speaking so DeeDee never hears her own voice!
  cleanupMic();
  try {{ window.speechSynthesis.cancel(); }} catch (_) {{}}

  isSpeaking = true;
  setOrbState("speaking", assistantName + " is speaking...", "Tap orb to interrupt & speak");

  const utt = new SpeechSynthesisUtterance(clean);
  const voice = pickPreferredVoice();
  if (voice) utt.voice = voice;
  utt.lang = voice ? voice.lang : "en-US";
  utt.rate = 1.03;
  utt.pitch = 1.04;

  let finished = false;
  const done = () => {{
    if (finished) return;
    finished = true;
    isSpeaking = false;
    if (shouldResumeAfter && autoLoopEnabled && !document.hidden) {{
      scheduleAutoListen(380);
    }} else {{
      setOrbState("idle", "Tap to talk to " + assistantName, "Hands-free paused");
    }}
  }};

  utt.onend = done;
  utt.onerror = done;
  // Safety timer in case mobile WebView drops onend event
  setTimeout(done, Math.min(18000, Math.max(3000, clean.length * 95)));

  try {{
    window.speechSynthesis.speak(utt);
  }} catch (_) {{
    done();
  }}
}}

function scheduleAutoListen(delayMs) {{
  if (resumeTimer) clearTimeout(resumeTimer);
  resumeTimer = setTimeout(() => {{
    resumeTimer = null;
    if (autoLoopEnabled && !isListening && !isSpeaking && !isProcessing && !document.hidden) {{
      startListening(true);
    }}
  }}, delayMs);
}}

function applyStatusPayload(data) {{
  if (!data) return;
  voiceReadyServer = !!data.voice_ready;
  if (data.assistant_name) {{
    assistantName = data.assistant_name;
    document.getElementById("assistantTitle").textContent = "⚡ " + assistantName;
  }}
  const dot = document.getElementById("statusDot");
  dot.className = "dot" + (data.busy_action ? " busy" : "");
  const proj = data.last_project ? (" • " + data.last_project) : "";
  const st = data.busy_action ? ("Running " + data.busy_action) : ("Online" + proj);
  document.getElementById("hostSub").textContent = (data.hostname || "PC") + " • " + st;

  const confirmBanner = document.getElementById("confirmBanner");
  if (data.confirm_pending && !data.busy_action) {{
    document.getElementById("confirmText").textContent =
      "⚠️ Confirm KABOOM - Rest Well? Tap Confirm or say 'confirm' / 'oo' (" +
      Math.max(0, Math.ceil(data.confirm_remaining_sec || 0)) + "s left).";
    confirmBanner.style.display = "block";
  }} else {{
    confirmBanner.style.display = "none";
  }}
  document.getElementById("cancelBanner").style.display = (data.busy_action === "Rest Well") ? "block" : "none";

  if (!greetedOnce) {{
    greetedOnce = true;
    addBubble("assistant", data.greeting || ("Hi! I'm " + assistantName + ". Listening now — how may I help you?"));
    // Immediately attempt hands-free auto-listening on open!
    if (autoLoopEnabled) startListening(true);
  }}
}}

async function refreshStatus() {{
  try {{
    const res = await fetch("/api/status", {{ headers: authHeaders() }});
    if (res.status === 401 || res.status === 403) {{
      document.getElementById("statusDot").className = "dot err";
      document.getElementById("hostSub").textContent = "Unauthorized — reopen from Telegram";
      setOrbState("idle", "Reopen from Telegram", "Session expired");
      return;
    }}
    if (!res.ok) return;
    applyStatusPayload(await res.json());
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

function toggleLiveScreen() {{ setLiveScreen(!liveScreenOn); }}
function toggleFullscreen() {{ document.getElementById("screenImgBox").classList.toggle("fullscreen"); }}

async function captureScreenOnce() {{
  if (screenInFlight) return;
  screenInFlight = true;
  const placeholder = document.getElementById("screenPlaceholder");
  const img = document.getElementById("screenImg");
  try {{
    const t0 = performance.now();
    const res = await fetch("/api/screen?t=" + Date.now(), {{ headers: authHeaders() }});
    if (!res.ok) {{
      let msg = "Screen unavailable";
      try {{ msg = (await res.json()).error || msg; }} catch (_) {{}}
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
    document.getElementById("screenMeta").textContent =
      "Live HD • " + Math.round(blob.size / 1024) + " KB (" + Math.round(performance.now() - t0) + "ms)";
    document.getElementById("screenClock").textContent = new Date().toLocaleTimeString();
  }} catch (_) {{
    placeholder.textContent = "Reconnecting screen feed...";
  }} finally {{
    screenInFlight = false;
  }}
}}

function handleAssistantResponse(data, userEchoText) {{
  if (userEchoText) addBubble("user", userEchoText);
  if (data.show_live === true) setLiveScreen(true);
  if (data.show_live === false) setLiveScreen(false);
  if (data.status) applyStatusPayload(data.status);

  const displayTxt = data.reply || data.spoken_reply || "";
  const spokenTxt = data.spoken_reply || data.reply || "";
  if (displayTxt) addBubble("assistant", displayTxt);

  const keepGoing = data.continue_listening !== false;
  if (!keepGoing && autoLoopEnabled) {{
    toggleAutoLoop();
  }}
  speakReply(spokenTxt, keepGoing);
}}

async function sendTextCommand(text) {{
  if (!text || !text.trim()) return;
  const clean = text.trim();
  cleanupMic();
  if (window.speechSynthesis) {{ try {{ window.speechSynthesis.cancel(); }} catch (_) {{}} isSpeaking = false; }}
  isProcessing = true;
  setOrbState("processing", assistantName + " is thinking...", '"' + clean + '"');
  try {{
    const res = await fetch("/api/command", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: JSON.stringify({{ text: clean }})
    }});
    const data = await res.json();
    isProcessing = false;
    handleAssistantResponse(data, clean);
  }} catch (_) {{
    isProcessing = false;
    addBubble("assistant", "❌ Network error talking to PC.");
    setOrbState("idle", "Tap to talk to " + assistantName, "Connection issue");
  }}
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
  if (resumeTimer) {{ clearTimeout(resumeTimer); resumeTimer = null; }}
  if (activeAudioCtx) {{ try {{ activeAudioCtx.close(); }} catch (_) {{}} activeAudioCtx = null; }}
  if (activeStream) {{
    try {{ activeStream.getTracks().forEach(t => t.stop()); }} catch (_) {{}}
    activeStream = null;
  }}
  if (activeSpeechRec) {{
    try {{ activeSpeechRec.onend = null; activeSpeechRec.onerror = null; activeSpeechRec.stop(); }} catch (_) {{}}
    activeSpeechRec = null;
  }}
  activeRecorder = null;
}}

function onOrbClick() {{
  if (tg && tg.HapticFeedback) {{
    try {{ tg.HapticFeedback.impactOccurred("light"); }} catch (_) {{}}
  }}
  // Tapping while DeeDee is speaking interrupts TTS and listens immediately!
  if (isSpeaking) {{
    if (window.speechSynthesis) {{ try {{ window.speechSynthesis.cancel(); }} catch (_) {{}} }}
    isSpeaking = false;
    startListening(false);
    return;
  }}
  // Tapping while recording sends immediately
  if (isListening) {{
    if (activeRecorder && activeRecorder.state === "recording") {{
      activeRecorder.stop();
      return;
    }}
    cleanupMic();
    setOrbState("idle", "Listening paused", "Tap orb to talk to " + assistantName);
    return;
  }}
  startListening(false);
}}

async function startListening(isAutoAttempt) {{
  if (isListening || isProcessing || isSpeaking) return;

  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!voiceReadyServer && SpeechRec) {{
    startBrowserSpeechRecognition(SpeechRec, isAutoAttempt);
    return;
  }}
  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder) {{
    await startGroqMediaRecorder(isAutoAttempt);
    return;
  }}
  if (SpeechRec) {{
    startBrowserSpeechRecognition(SpeechRec, isAutoAttempt);
    return;
  }}
  setOrbState("idle", "Mic unavailable here", "Use the text bar or buttons below");
}}

function startBrowserSpeechRecognition(SpeechRec, isAutoAttempt) {{
  try {{
    const rec = new SpeechRec();
    activeSpeechRec = rec;
    isListening = true;
    rec.lang = "en-US";
    rec.interimResults = true;
    rec.continuous = false;
    setOrbState("listening", "Listening to you...", "Speak naturally — I'll answer right back");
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
      const err = ev.error;
      cleanupMic();
      if (isAutoAttempt && (err === "not-allowed" || err === "service-not-allowed")) {{
        setOrbState("idle", "Tap once to wake " + assistantName + "'s mic", "Then hands-free conversation runs automatically!");
        return;
      }}
      if (err === "no-speech" && autoLoopEnabled) {{
        scheduleAutoListen(500);
        return;
      }}
      setOrbState("idle", "Tap to talk to " + assistantName, "Mic: " + err);
    }};
    rec.onend = () => {{
      const spoken = finalText.trim();
      cleanupMic();
      if (spoken) {{
        sendTextCommand(spoken);
      }} else if (autoLoopEnabled && !document.hidden) {{
        scheduleAutoListen(500);
      }} else {{
        setOrbState("idle", "Tap to talk to " + assistantName, "Ready");
      }}
    }};
    rec.start();
  }} catch (_) {{
    cleanupMic();
    setOrbState("idle", "Tap once to wake " + assistantName + "'s mic", "Auto-listening resumes after first tap");
  }}
}}

async function startGroqMediaRecorder(isAutoAttempt) {{
  try {{
    const stream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
    activeStream = stream;
    isListening = true;
    recChunks = [];

    const mimeCandidates = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
    const pickedMime = mimeCandidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || "";
    const rec = pickedMime ? new MediaRecorder(stream, {{ mimeType: pickedMime }}) : new MediaRecorder(stream);
    activeRecorder = rec;

    let heardSpeech = false;
    rec.ondataavailable = (ev) => {{ if (ev.data && ev.data.size > 0) recChunks.push(ev.data); }};
    rec.onstop = async () => {{
      const mime = rec.mimeType || pickedMime || "audio/webm";
      const blob = new Blob(recChunks, {{ type: mime }});
      const spoke = heardSpeech;
      cleanupMic();
      if (!spoke || blob.size < 450) {{
        if (autoLoopEnabled && !document.hidden) {{
          scheduleAutoListen(450);
        }} else {{
          setOrbState("idle", "Tap to talk to " + assistantName, "Ready");
        }}
        return;
      }}
      await uploadVoiceBlob(blob, mime);
    }};

    setOrbState("listening", "Listening to you...", "Speak naturally — auto-sends when you pause");
    rec.start(250);

    try {{
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      const ctx = new AudioCtx();
      activeAudioCtx = ctx;
      const src = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 512;
      src.connect(analyser);
      const buf = new Uint8Array(analyser.fftSize);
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
        document.getElementById("meterFill").style.width = Math.min(100, Math.round(rms * 420)) + "%";

        const now = performance.now();
        if (rms > 0.030) {{
          heardSpeech = true;
          silenceStart = 0;
        }} else if (heardSpeech) {{
          if (!silenceStart) silenceStart = now;
          else if (now - silenceStart > 1300 && activeRecorder && activeRecorder.state === "recording") {{
            activeRecorder.stop();
            return;
          }}
        }}
        silenceRaf = requestAnimationFrame(tick);
      }};
      silenceRaf = requestAnimationFrame(tick);
    }} catch (_) {{
      heardSpeech = true;
    }}

    recordTimeout = setTimeout(() => {{
      if (activeRecorder && activeRecorder.state === "recording") activeRecorder.stop();
    }}, 14000);
  }} catch (_) {{
    cleanupMic();
    if (isAutoAttempt) {{
      setOrbState("idle", "Tap once to wake " + assistantName + "'s mic", "Your phone needs 1 tap to unlock hands-free mic");
    }} else {{
      setOrbState("idle", "Mic permission blocked", "Allow Microphone access in Telegram/browser settings");
    }}
  }}
}}

async function uploadVoiceBlob(blob, mime) {{
  isProcessing = true;
  setOrbState("processing", assistantName + " is thinking...", "Transcribing & responding...");
  try {{
    const res = await fetch("/api/voice", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": mime }}),
      body: blob
    }});
    const data = await res.json();
    isProcessing = false;
    handleAssistantResponse(data, data.transcript || "");
  }} catch (_) {{
    isProcessing = false;
    addBubble("assistant", "❌ Network error uploading voice.");
    setOrbState("idle", "Tap to talk to " + assistantName, "Try again");
  }}
}}

if (window.speechSynthesis) {{
  try {{ window.speechSynthesis.onvoiceschanged = () => pickPreferredVoice(); }} catch (_) {{}}
}}

refreshStatus();
setInterval(() => {{ if (!document.hidden) refreshStatus(); }}, 2500);
</script>
</body>
</html>
"""
