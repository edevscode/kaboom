"""Pure Voice-First Mobile Assistant UI for DeeDee (KABOOM - Remote).

Designed for rock-solid Android & iOS Telegram WebView voice interaction:
- ZERO repeated microphone permission popups: calls `getUserMedia()` ONCE on the user's
  first orb tap, keeps that single `MediaStream` + `AnalyserNode` open across turns, and
  simply mutes/unmutes `track.enabled` while thinking or speaking (never stopping &
  re-requesting mic permission between turns!).
- GUARANTEED audible voice on mobile WebViews: unlocks ONE persistent Web Audio
  `AudioContext` synchronously inside the user's first tap, then decodes & plays server
  `/api/tts` WAV audio via `decodeAudioData()` -> `AudioBufferSourceNode` (which stays
  permanently unlocked even after async `fetch()` calls, unlike `<audio>.play()`).
- Pure Voice-First flow (zero typing input, zero chat wall):
  Tap orb once -> DeeDee greets you aloud -> continuous back-and-forth voice requests ->
  say "That's all" / "Bye DeeDee" (or 30s idle) -> quiet Standby listening for "DeeDee"
  on the SAME open mic stream -> 90s deep standby idle releases mic cleanly.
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
<meta name="theme-color" content="#070a11" />
<title>{safe_name}</title>
<script src="https://telegram.org/js/telegram-web-app.js"></script>
<style>
  :root {{
    --bg: #070a11;
    --surface: rgba(255,255,255,0.04);
    --border: rgba(255,255,255,0.09);
    --text: #f1f5fd;
    --muted: #8a9bb8;
    --standby: #6366f1;
    --listen: #22d3ee;
    --think: #a855f7;
    --speak: #22c55e;
    --danger: #ef4444;
    --amber: #f59e0b;
  }}
  * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
  html, body {{
    margin: 0; padding: 0; height: 100%; background: var(--bg); color: var(--text);
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Inter, sans-serif;
    overflow: hidden;
  }}
  .app {{
    max-width: 480px; height: 100dvh; margin: 0 auto;
    padding: 14px 16px calc(22px + env(safe-area-inset-bottom));
    display: flex; flex-direction: column; justify-content: space-between; gap: 12px;
  }}
  .topbar {{
    display: flex; align-items: center; justify-content: space-between; gap: 8px;
  }}
  .brand {{ display: flex; align-items: center; gap: 9px; min-width: 0; }}
  .dot {{
    width: 9px; height: 9px; border-radius: 50%; background: var(--speak);
    box-shadow: 0 0 10px var(--speak); flex-shrink: 0;
  }}
  .dot.busy {{ background: var(--amber); box-shadow: 0 0 10px var(--amber); }}
  .dot.err {{ background: var(--danger); box-shadow: 0 0 10px var(--danger); }}
  .name {{ font-size: 15px; font-weight: 700; letter-spacing: 0.3px; }}
  .host {{ font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }}
  .pill {{
    border: 1px solid var(--border); background: var(--surface); color: var(--text);
    border-radius: 999px; padding: 7px 13px; font-size: 12px; font-weight: 600; cursor: pointer;
  }}
  .pill.active {{
    background: rgba(34,211,238,0.16); border-color: rgba(34,211,238,0.55); color: var(--listen);
  }}
  .screen-card {{
    background: #04060a; border: 1px solid var(--border);
    border-radius: 16px; overflow: hidden; display: none; flex-direction: column; flex-shrink: 0;
  }}
  .screen-card.open {{ display: flex; }}
  .screen-head {{
    display: flex; align-items: center; justify-content: space-between;
    padding: 6px 12px; background: rgba(255,255,255,0.03); font-size: 11px; color: var(--muted);
  }}
  .screen-img-box {{
    position: relative; width: 100%; aspect-ratio: 16 / 9; background: #020306;
    display: flex; align-items: center; justify-content: center; overflow: hidden;
  }}
  .screen-img-box img {{ width: 100%; height: 100%; object-fit: contain; display: block; cursor: zoom-in; }}
  .screen-img-box.fullscreen {{
    position: fixed; inset: 0; z-index: 999; width: 100vw; height: 100vh;
    aspect-ratio: auto; background: #000;
  }}
  .screen-img-box.fullscreen img {{ cursor: zoom-out; }}
  .screen-placeholder {{ font-size: 12px; color: var(--muted); padding: 12px; text-align: center; }}

  .safety-banner {{
    border-radius: 14px; padding: 11px 14px; font-size: 13px; line-height: 1.4;
    background: rgba(245,158,11,0.12); border: 1px solid rgba(245,158,11,0.55);
    display: none; flex-shrink: 0;
  }}
  .safety-banner.danger {{
    background: rgba(239,68,68,0.14); border-color: rgba(239,68,68,0.6);
  }}
  .safety-actions {{ display: flex; gap: 8px; margin-top: 9px; }}
  .btn-danger {{
    flex: 1; padding: 10px; border: none; border-radius: 10px; font-weight: 700; font-size: 13px;
    background: var(--danger); color: #fff; cursor: pointer;
  }}
  .btn-ghost {{
    flex: 1; padding: 10px; border: 1px solid var(--border); border-radius: 10px;
    font-weight: 700; font-size: 13px; background: rgba(255,255,255,0.07); color: var(--text); cursor: pointer;
  }}

  /* Full-stage centered Voice Orb */
  .stage {{
    flex: 1; display: flex; flex-direction: column; align-items: center; justify-content: center;
    gap: 22px; min-height: 0;
  }}
  .orb-wrap {{
    position: relative; width: 210px; height: 210px;
    display: flex; align-items: center; justify-content: center;
  }}
  .aura {{
    position: absolute; inset: -16px; border-radius: 50%;
    background: radial-gradient(circle, rgba(99,102,241,0.22), transparent 68%);
    transition: transform 0.12s ease, background 0.35s ease; pointer-events: none;
  }}
  .ring {{
    position: absolute; inset: 10px; border-radius: 50%;
    border: 2px solid rgba(99,102,241,0.35); pointer-events: none;
    transition: border-color 0.25s ease, transform 0.12s ease;
  }}
  .orb {{
    width: 158px; height: 158px; border-radius: 50%; border: none; cursor: pointer;
    position: relative; z-index: 2;
    background: radial-gradient(circle at 35% 30%, #263152, #0d1322 72%);
    box-shadow: 0 18px 48px rgba(0,0,0,0.65), inset 0 0 0 2px rgba(99,102,241,0.45);
    color: #fff; font-size: 46px; display: flex; align-items: center; justify-content: center;
    transition: transform 0.15s ease, box-shadow 0.3s ease, background 0.3s ease;
  }}
  .orb:active {{ transform: scale(0.95); }}

  /* Standby breathing */
  .orb-wrap.standby .ring {{ animation: breathe 3.0s ease-in-out infinite; border-color: rgba(99,102,241,0.48); }}
  /* Awake & Listening */
  .orb-wrap.listening .aura {{ background: radial-gradient(circle, rgba(34,211,238,0.34), transparent 68%); }}
  .orb-wrap.listening .ring {{ border-color: rgba(34,211,238,0.85); animation: ripple 1.5s ease-out infinite; }}
  .orb-wrap.listening .orb {{
    background: radial-gradient(circle at 35% 30%, #0ea5e9, #1d4ed8 78%);
    box-shadow: 0 0 54px rgba(34,211,238,0.52), inset 0 0 0 2px rgba(255,255,255,0.45);
  }}
  /* Thinking */
  .orb-wrap.thinking .aura {{ background: radial-gradient(circle, rgba(168,85,247,0.34), transparent 68%); }}
  .orb-wrap.thinking .ring {{ border-color: rgba(168,85,247,0.9); animation: ripple 0.9s ease-out infinite; }}
  .orb-wrap.thinking .orb {{
    background: radial-gradient(circle at 35% 30%, #9333ea, #4338ca 78%);
    box-shadow: 0 0 50px rgba(168,85,247,0.52);
  }}
  /* DeeDee Speaking */
  .orb-wrap.speaking .aura {{ background: radial-gradient(circle, rgba(34,197,94,0.34), transparent 68%); }}
  .orb-wrap.speaking .ring {{ border-color: rgba(34,197,94,0.9); animation: speakwave 0.85s ease-in-out infinite; }}
  .orb-wrap.speaking .orb {{
    background: radial-gradient(circle at 35% 30%, #22c55e, #047857 78%);
    box-shadow: 0 0 54px rgba(34,197,94,0.52), inset 0 0 0 2px rgba(255,255,255,0.42);
  }}
  /* Stopped / Ready to tap */
  .orb-wrap.stopped .ring {{ animation: breathe 3.4s ease-in-out infinite; border-color: rgba(99,102,241,0.35); }}
  .orb-wrap.stopped .orb {{
    background: radial-gradient(circle at 35% 30%, #253358, #0e1424 75%);
    box-shadow: 0 12px 36px rgba(0,0,0,0.6), inset 0 0 0 2px rgba(99,102,241,0.45);
  }}

  @keyframes breathe {{
    0%, 100% {{ transform: scale(1); opacity: 0.45; }}
    50% {{ transform: scale(1.08); opacity: 0.9; }}
  }}
  @keyframes ripple {{
    0% {{ transform: scale(1); opacity: 0.95; }}
    100% {{ transform: scale(1.28); opacity: 0; }}
  }}
  @keyframes speakwave {{
    0%, 100% {{ transform: scale(1.02); opacity: 0.65; }}
    50% {{ transform: scale(1.16); opacity: 1; }}
  }}

  .state-title {{ font-size: 18px; font-weight: 700; text-align: center; letter-spacing: 0.2px; }}
  .state-sub {{
    font-size: 13px; color: var(--muted); text-align: center;
    max-width: 310px; line-height: 1.45; min-height: 36px;
  }}
  .footer {{
    display: flex; justify-content: center; gap: 10px; flex-shrink: 0;
  }}
  .foot-btn {{
    border: 1px solid var(--border); background: var(--surface); color: var(--muted);
    border-radius: 999px; padding: 10px 20px; font-size: 13px; font-weight: 600; cursor: pointer;
  }}
  .foot-btn.primary {{ color: var(--text); border-color: rgba(255,255,255,0.2); }}
</style>
</head>
<body>
<div class="app">
  <div class="topbar">
    <div class="brand">
      <div id="statusDot" class="dot"></div>
      <div style="min-width:0">
        <div class="name" id="assistantTitle">⚡ {safe_name}</div>
        <div class="host" id="hostSub">Connecting...</div>
      </div>
    </div>
    <button id="liveToggleBtn" class="pill" onclick="toggleLiveScreen()">👁️ Live</button>
  </div>

  <div id="screenCard" class="screen-card">
    <div class="screen-head">
      <span id="screenMeta">Live PC Screen</span>
      <span id="screenClock">--:--:--</span>
    </div>
    <div id="screenImgBox" class="screen-img-box" onclick="toggleFullscreen()">
      <div id="screenPlaceholder" class="screen-placeholder">Capturing screen...</div>
      <img id="screenImg" alt="Live PC Screen" style="display:none" />
    </div>
  </div>

  <div id="confirmBanner" class="safety-banner">
    <div id="confirmText">⚠️ Say "confirm" or tap below to shut down.</div>
    <div class="safety-actions">
      <button class="btn-danger" onclick="sendDirectControl('confirm')">✅ Confirm Rest Well</button>
      <button class="btn-ghost" onclick="sendDirectControl('cancel')">❌ Cancel</button>
    </div>
  </div>

  <div id="cancelBanner" class="safety-banner danger">
    <div>⏳ Rest Well shutdown countdown active</div>
    <div class="safety-actions">
      <button class="btn-danger" onclick="sendDirectControl('cancel')">🛑 Cancel Shutdown</button>
    </div>
  </div>

  <div class="stage">
    <div id="orbWrap" class="orb-wrap stopped">
      <div id="orbAura" class="aura"></div>
      <div id="orbRing" class="ring"></div>
      <button id="orbBtn" class="orb" onclick="onOrbTap()" aria-label="Talk with {safe_name}">🎙️</button>
    </div>
    <div id="stateTitle" class="state-title">Tap orb to talk with {safe_name}</div>
    <div id="stateSub" class="state-sub">1 tap unlocks voice &amp; audio (make sure media volume is up)</div>
  </div>

  <div class="footer">
    <button id="modeBtn" class="foot-btn primary" onclick="toggleMicPower()">🎤 Start Voice</button>
  </div>
</div>

<audio id="ttsPlayer" playsinline style="display:none"></audio>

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

// Assistant state machine: "stopped" | "standby" | "awake"
// Prompt sub-state: "idle" | "collecting" (15s silence timer) | "confirming" ("anything else?")
const PROMPT_IDLE_MS = 15000;   // 15s quiet after dictating -> ask "anything else to add?"
const STANDBY_IDLE_MS = 180000; // 3 min quiet in standby -> release mic to save battery

let assistantName = "{safe_name}";
let serverGreeting = "Hi! I'm {safe_name}. How are you? How may I help you?";
let voiceReadyServer = false;
let sessionMode = "stopped";
let promptMode = "idle";        // "idle" | "collecting" | "confirming"
let promptHasText = false;
let lastPromptSpeechTs = 0;
let isRecordingTurn = false;
let isSpeaking = false;
let isThinking = false;
let isStartingSession = false;
let expectingLongSpeech = false;
let fieldDictationDeadline = 0;
let fieldDictationLabel = "";
let lastActivityTs = Date.now();

// Single persistent Web Audio context (permanently unlocked on 1st user tap -> guaranteed audible!)
let playbackAudioCtx = null;
let activeAudioSource = null;
let speakFinishTimer = null;
let lastTtsUrl = null;

// Single persistent microphone stream (acquired ONCE -> ZERO repeat permission popups!)
let persistentStream = null;
let micAnalyser = null;
let micSourceNode = null;
let micHighpassNode = null;
let micLowpassNode = null;
let micPresenceNode = null;
let micMeterBuf = null;
let micFreqBuf = null;
let rollingNoiseFloor = 0.008;
let activeRecorder = null;
let activeTurnHeardSpeech = false;
let activeTurnPeakRms = 0;
let activeTurnManualStop = false;
let silenceRaf = null;
let recordTimeout = null;
let resumeTimer = null;

// Live screen handles
let liveScreenOn = false;
let liveTimer = null;
let screenInFlight = false;
let lastScreenUrl = null;
let lastScreenEtag = "";

function triggerWarmup() {{
  try {{
    fetch("/api/warmup", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: "{{}}"
    }}).catch(() => {{}});
  }} catch (_) {{}}
}}

function setVisualState(cls, icon, title, sub) {{
  const wrap = document.getElementById("orbWrap");
  wrap.className = "orb-wrap " + cls;
  document.getElementById("orbBtn").textContent = icon;
  document.getElementById("stateTitle").textContent = title;
  if (sub !== undefined) document.getElementById("stateSub").textContent = sub;
  const mBtn = document.getElementById("modeBtn");
  mBtn.textContent = (sessionMode === "stopped") ? "🎤 Start Voice" : "⏹️ Stop Mic";
}}

function unlockWebAudio() {{
  try {{
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return null;
    if (!playbackAudioCtx) {{
      playbackAudioCtx = new Ctx();
    }}
    if (playbackAudioCtx.state === "suspended") {{
      playbackAudioCtx.resume().catch(() => {{}});
    }}
    // Play a 1-sample silent buffer synchronously inside tap gesture to permanently unlock mobile WebView audio
    const silentBuf = playbackAudioCtx.createBuffer(1, 1, 22050);
    const silentSrc = playbackAudioCtx.createBufferSource();
    silentSrc.buffer = silentBuf;
    silentSrc.connect(playbackAudioCtx.destination);
    silentSrc.start(0);
    return playbackAudioCtx;
  }} catch (_) {{
    return null;
  }}
}}

function playChime(type) {{
  try {{
    const ctx = playbackAudioCtx || unlockWebAudio();
    if (!ctx) return;
    if (ctx.state === "suspended") ctx.resume().catch(() => {{}});
    const now = ctx.currentTime + 0.01;
    const notes = type === "wake" ? [523.25, 659.25] : [523.25, 392.0];
    notes.forEach((freq, idx) => {{
      const osc = ctx.createOscillator();
      const gain = ctx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.11);
      gain.gain.setValueAtTime(0.0001, now + idx * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.24, now + idx * 0.11 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.11 + 0.18);
      osc.connect(gain);
      gain.connect(ctx.destination);
      osc.start(now + idx * 0.11);
      osc.stop(now + idx * 0.11 + 0.2);
    }});
  }} catch (_) {{}}
}}

function setMicTracksMuted(muted) {{
  if (!persistentStream) return;
  try {{
    persistentStream.getAudioTracks().forEach(t => {{
      t.enabled = !muted;
    }});
  }} catch (_) {{}}
}}

function hasLivePersistentMic() {{
  if (!persistentStream) return false;
  const tracks = persistentStream.getAudioTracks();
  return tracks.length > 0 && tracks.some(t => t.readyState === "live");
}}

async function ensurePersistentMicStream() {{
  if (hasLivePersistentMic()) {{
    return persistentStream;
  }}
  releasePersistentMic();
  if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {{
    throw new Error("Microphone unavailable in this WebView");
  }}
  // Disable ALL browser WebRTC APM flags (echoCancellation, noiseSuppression, autoGainControl)
  // so Android WebView NEVER drops into quiet VoIP MODE_IN_COMMUNICATION (-12 dB speaker throttle!).
  // Server-side DSP handles voice isolation cleanly while Android stays on full-volume Media speaker!
  const stream = await navigator.mediaDevices.getUserMedia({{
    audio: {{
      echoCancellation: false,
      noiseSuppression: false,
      autoGainControl: false
    }}
  }});
  persistentStream = stream;

  // Bind ONE persistent voice-isolated analyser chain onto the unlocked AudioContext
  // (High-pass 115 Hz cuts fan/AC/rumble -> Low-pass 3800 Hz cuts hiss -> Presence boost 1600 Hz)
  try {{
    const ctx = playbackAudioCtx || unlockWebAudio();
    if (ctx) {{
      micSourceNode = ctx.createMediaStreamSource(stream);
      micHighpassNode = ctx.createBiquadFilter();
      micHighpassNode.type = "highpass";
      micHighpassNode.frequency.value = 115;
      micHighpassNode.Q.value = 0.707;

      micLowpassNode = ctx.createBiquadFilter();
      micLowpassNode.type = "lowpass";
      micLowpassNode.frequency.value = 3800;
      micLowpassNode.Q.value = 0.707;

      micPresenceNode = ctx.createBiquadFilter();
      micPresenceNode.type = "peaking";
      micPresenceNode.frequency.value = 1600;
      micPresenceNode.Q.value = 1.0;
      micPresenceNode.gain.value = 2.5;

      micAnalyser = ctx.createAnalyser();
      micAnalyser.fftSize = 512;
      micAnalyser.smoothingTimeConstant = 0.35;

      micSourceNode.connect(micHighpassNode);
      micHighpassNode.connect(micLowpassNode);
      micLowpassNode.connect(micPresenceNode);
      micPresenceNode.connect(micAnalyser);

      micMeterBuf = new Uint8Array(micAnalyser.fftSize);
      micFreqBuf = new Uint8Array(micAnalyser.frequencyBinCount);
      rollingNoiseFloor = 0.008;
    }}
  }} catch (_) {{
    micAnalyser = null;
  }}
  return stream;
}}

function stopCurrentRecorder(discard) {{
  isRecordingTurn = false;
  if (silenceRaf) {{ cancelAnimationFrame(silenceRaf); silenceRaf = null; }}
  if (recordTimeout) {{ clearTimeout(recordTimeout); recordTimeout = null; }}
  if (resumeTimer) {{ clearTimeout(resumeTimer); resumeTimer = null; }}
  const rec = activeRecorder;
  activeRecorder = null;
  if (rec) {{
    if (discard) {{
      rec.ondataavailable = null;
      rec.onstop = null;
    }}
    try {{
      if (rec.state === "recording") rec.stop();
    }} catch (_) {{}}
  }}
  // Pause mic tracks cleanly WITHOUT closing stream (zero repeat permission popups!)
  setMicTracksMuted(true);
  document.getElementById("orbAura").style.transform = "scale(1)";
}}

function releasePersistentMic() {{
  stopCurrentRecorder(true);
  for (const node of [micSourceNode, micHighpassNode, micLowpassNode, micPresenceNode]) {{
    if (node) {{
      try {{ node.disconnect(); }} catch (_) {{}}
    }}
  }}
  micSourceNode = null;
  micHighpassNode = null;
  micLowpassNode = null;
  micPresenceNode = null;
  micAnalyser = null;
  micMeterBuf = null;
  micFreqBuf = null;
  rollingNoiseFloor = 0.008;
  if (persistentStream) {{
    try {{ persistentStream.getTracks().forEach(t => t.stop()); }} catch (_) {{}}
    persistentStream = null;
  }}
}}

function stopSpeaking() {{
  isSpeaking = false;
  if (speakFinishTimer) {{ clearTimeout(speakFinishTimer); speakFinishTimer = null; }}
  if (activeAudioSource) {{
    try {{ activeAudioSource.onended = null; activeAudioSource.stop(); }} catch (_) {{}}
    try {{ activeAudioSource.disconnect(); }} catch (_) {{}}
    activeAudioSource = null;
  }}
  const player = document.getElementById("ttsPlayer");
  try {{ player.pause(); player.currentTime = 0; }} catch (_) {{}}
  if (window.speechSynthesis) {{
    try {{ window.speechSynthesis.cancel(); }} catch (_) {{}}
  }}
}}

function decodeBase64ToArrayBuffer(b64) {{
  const bin = atob(b64);
  const len = bin.length;
  const bytes = new Uint8Array(len);
  for (let i = 0; i < len; i++) bytes[i] = bin.charCodeAt(i);
  return bytes.buffer;
}}

async function speakAloud(text, onDone, inlineTtsB64) {{
  const clean = (text || "").trim();
  if (!clean) {{
    if (onDone) onDone();
    return;
  }}

  stopCurrentRecorder(true);
  stopSpeaking();
  isSpeaking = true;
  setVisualState("speaking", "🔊", assistantName + " is speaking", "Tap orb to interrupt");

  let finished = false;
  const finish = () => {{
    if (finished) return;
    finished = true;
    if (speakFinishTimer) {{ clearTimeout(speakFinishTimer); speakFinishTimer = null; }}
    activeAudioSource = null;
    isSpeaking = false;
    lastActivityTs = Date.now();
    if (onDone) onDone();
  }};

  // Primary: Use inline WAV from /api/voice or /api/execute (0ms network wait!), else fetch /api/tts
  try {{
    let arrBuf = null;
    if (inlineTtsB64) {{
      try {{ arrBuf = decodeBase64ToArrayBuffer(inlineTtsB64); }} catch (_) {{ arrBuf = null; }}
    }}
    if (!arrBuf) {{
      const res = await fetch("/api/tts", {{
        method: "POST",
        headers: authHeaders({{ "Content-Type": "application/json" }}),
        body: JSON.stringify({{ text: clean }})
      }});
      if (res.ok && isSpeaking) {{
        arrBuf = await res.arrayBuffer();
      }}
    }}
    if (arrBuf && isSpeaking) {{
      if (!isSpeaking) return;

      const ctx = playbackAudioCtx || unlockWebAudio();
      if (ctx) {{
        if (ctx.state === "suspended") {{
          await ctx.resume().catch(() => {{}});
        }}
        const decoded = await ctx.decodeAudioData(arrBuf.slice(0));
        if (!isSpeaking) return;
        const src = ctx.createBufferSource();
        // Clean, transparent vocal playback (ZERO WaveShaper overdrive!):
        // Subtle +2 dB presence clarity + clean 1.35x gain + gentle safety limiter.
        const presence = ctx.createBiquadFilter();
        presence.type = "peaking";
        presence.frequency.setValueAtTime(2600, ctx.currentTime);
        presence.Q.setValueAtTime(1.0, ctx.currentTime);
        presence.gain.setValueAtTime(2.0, ctx.currentTime);

        const gain = ctx.createGain();
        gain.gain.setValueAtTime(1.35, ctx.currentTime);

        const limiter = ctx.createDynamicsCompressor();
        limiter.threshold.setValueAtTime(-2.5, ctx.currentTime);
        limiter.knee.setValueAtTime(6, ctx.currentTime);
        limiter.ratio.setValueAtTime(12, ctx.currentTime);
        limiter.attack.setValueAtTime(0.003, ctx.currentTime);
        limiter.release.setValueAtTime(0.10, ctx.currentTime);

        src.buffer = decoded;
        src.connect(presence);
        presence.connect(gain);
        gain.connect(limiter);
        limiter.connect(ctx.destination);
        activeAudioSource = src;
        src.onended = finish;
        const safetyMs = Math.min(20000, Math.max(1800, Math.ceil(decoded.duration * 1000) + 1200));
        speakFinishTimer = setTimeout(finish, safetyMs);
        src.start(0);
        return;
      }}

      // Secondary fallback: HTML5 <audio> element
      const blob = new Blob([arrBuf], {{ type: "audio/wav" }});
      const url = URL.createObjectURL(blob);
      if (lastTtsUrl) URL.revokeObjectURL(lastTtsUrl);
      lastTtsUrl = url;
      const player = document.getElementById("ttsPlayer");
      player.onended = finish;
      player.onerror = () => fallbackBrowserTTS(clean, finish);
      player.src = url;
      await player.play();
      return;
    }}
  }} catch (_) {{}}

  if (!isSpeaking) return;
  fallbackBrowserTTS(clean, finish);
}}

function fallbackBrowserTTS(clean, finish) {{
  if (!window.speechSynthesis) {{
    setTimeout(finish, 900);
    return;
  }}
  try {{
    window.speechSynthesis.cancel();
    const utt = new SpeechSynthesisUtterance(clean);
    utt.lang = "en-US";
    utt.rate = 1.03;
    utt.onend = finish;
    utt.onerror = finish;
    speakFinishTimer = setTimeout(finish, Math.min(16000, Math.max(2500, clean.length * 90)));
    window.speechSynthesis.speak(utt);
  }} catch (_) {{
    setTimeout(finish, 800);
  }}
}}

function scheduleListenLoop(delayMs) {{
  if (resumeTimer) clearTimeout(resumeTimer);
  resumeTimer = setTimeout(() => {{
    resumeTimer = null;
    if (sessionMode !== "stopped" && !isRecordingTurn && !isSpeaking && !isThinking && !document.hidden) {{
      startTurnRecording();
    }}
  }}, delayMs);
}}

function enterStandby(withChime) {{
  sessionMode = "standby";
  promptMode = "idle";
  promptHasText = false;
  expectingLongSpeech = false;
  lastActivityTs = Date.now();
  if (withChime) playChime("sleep");
  setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
  scheduleListenLoop(300);
}}

function enterStopped(reason) {{
  sessionMode = "stopped";
  promptMode = "idle";
  promptHasText = false;
  isStartingSession = false;
  expectingLongSpeech = false;
  fieldDictationDeadline = 0;
  fieldDictationLabel = "";
  stopSpeaking();
  releasePersistentMic();
  setVisualState("stopped", "🎙️", "Tap orb to talk with " + assistantName, reason || "1 tap unlocks voice & audio");
}}

async function beginVoiceSession() {{
  if (isStartingSession) return;
  isStartingSession = true;
  unlockWebAudio();
  triggerWarmup();
  setVisualState("thinking", "🎙️", "Connecting mic...", "Allow mic once — never asks again");
  try {{
    await ensurePersistentMicStream();
  }} catch (_) {{
    isStartingSession = false;
    enterStopped("Please allow Microphone permission once, then tap orb");
    return;
  }}
  isStartingSession = false;
  if (playbackAudioCtx && playbackAudioCtx.state === "suspended") {{
    await playbackAudioCtx.resume().catch(() => {{}});
  }}
  sessionMode = "standby";
  promptMode = "idle";
  promptHasText = false;
  lastActivityTs = Date.now();
  playChime("wake");
  // Greet aloud via loud Web Audio, then sit calmly in strict keyword-only Standby!
  speakAloud(serverGreeting, () => {{
    if (sessionMode === "stopped") return;
    setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
    scheduleListenLoop(140);
  }});
}}

function toggleMicPower() {{
  unlockWebAudio();
  if (sessionMode === "stopped") {{
    beginVoiceSession();
  }} else {{
    enterStopped("Paused — tap orb to talk again");
  }}
}}

function onOrbTap() {{
  unlockWebAudio();
  if (tg && tg.HapticFeedback) {{
    try {{ tg.HapticFeedback.impactOccurred("light"); }} catch (_) {{}}
  }}

  // 1. First tap (or after stopped) -> acquire mic ONCE, unlock audio, and greet aloud!
  if (sessionMode === "stopped" || !hasLivePersistentMic()) {{
    beginVoiceSession();
    return;
  }}

  // 2. Interrupt DeeDee mid-sentence so you can speak immediately
  if (isSpeaking) {{
    stopSpeaking();
    lastActivityTs = Date.now();
    if (promptMode === "collecting") {{
      setVisualState("listening", "🎙️", "Taking your prompt...", "Speak your prompt now");
    }} else if (promptMode === "confirming") {{
      setVisualState("listening", "🎙️", "Anything else to add?", 'Say "No" to send or "Yes" to add more');
    }} else {{
      sessionMode = "standby";
      setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
    }}
    scheduleListenLoop(160);
    return;
  }}

  // 3. If actively recording speech, finish current clip early & send right away
  if (activeRecorder && activeRecorder.state === "recording") {{
    if (promptMode === "collecting" && promptHasText && !activeTurnHeardSpeech) {{
      finalizePromptOnIdle();
      return;
    }}
    activeTurnHeardSpeech = true;
    activeTurnManualStop = true;
    activeRecorder.stop();
    return;
  }}

  // 4. Tapping orb in Standby confirms DeeDee is ready & listening
  if (sessionMode === "standby") {{
    stopCurrentRecorder(true);
    lastActivityTs = Date.now();
    playChime("wake");
    speakAloud("I'm ready. Give me a command whenever you need me.", () => {{
      if (sessionMode === "stopped") return;
      setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
      scheduleListenLoop(200);
    }});
  }}
}}

function startTurnRecording() {{
  if (sessionMode === "stopped" || isRecordingTurn || isSpeaking || isThinking) return;
  if (!hasLivePersistentMic() || !window.MediaRecorder) {{
    enterStopped("Tap orb to reconnect microphone");
    return;
  }}

  const isPromptCollect = (promptMode === "collecting");
  const isPromptConfirm = (promptMode === "confirming");
  if (expectingLongSpeech && fieldDictationDeadline > 0 && Date.now() > fieldDictationDeadline) {{
    expectingLongSpeech = false;
    fieldDictationDeadline = 0;
    fieldDictationLabel = "";
  }}
  const isFieldDictation = (!isPromptCollect && !isPromptConfirm && expectingLongSpeech);
  const isStandby = (!isPromptCollect && !isPromptConfirm && !isFieldDictation);
  // Re-enable the SAME persistent mic tracks (ZERO getUserMedia calls -> ZERO permission popups!)
  setMicTracksMuted(false);

  const chunks = [];
  const mimeCandidates = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
  const pickedMime = mimeCandidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || "";

  let rec;
  try {{
    // 16 kbps Opus = crystal-clear 16 kHz wideband voice at ~2 KB/s (ultra-low mobile data!)
    const recOpts = pickedMime
      ? {{ mimeType: pickedMime, audioBitsPerSecond: 16000 }}
      : {{ audioBitsPerSecond: 16000 }};
    rec = new MediaRecorder(persistentStream, recOpts);
  }} catch (_) {{
    try {{
      rec = pickedMime
        ? new MediaRecorder(persistentStream, {{ mimeType: pickedMime }})
        : new MediaRecorder(persistentStream);
    }} catch (_e2) {{
      enterStopped("Tap orb to restart microphone");
      return;
    }}
  }}

  activeRecorder = rec;
  isRecordingTurn = true;
  if (isPromptCollect) {{
    setVisualState(
      "listening",
      "🎙️",
      "Taking your prompt...",
      promptHasText ? "Say that's all to send now • or pause 15s" : "Speak your prompt • say that's all when done"
    );
  }} else if (isPromptConfirm) {{
    setVisualState("listening", "🎙️", "Anything else to add?", 'Say "No" to send, "Yes" to add, or "Cancel"');
  }} else if (isFieldDictation) {{
    setVisualState("listening", "🎙️", fieldDictationLabel || "Listening...", 'Speak now • or say "Cancel"');
  }} else {{
    setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
  }}

  activeTurnHeardSpeech = false;
  activeTurnPeakRms = 0;
  activeTurnManualStop = false;
  const minNearPeakRms = isStandby ? 0.036 : 0.024;
  rec.ondataavailable = (ev) => {{
    if (ev.data && ev.data.size > 0) chunks.push(ev.data);
  }};
  rec.onstop = async () => {{
    const mime = rec.mimeType || pickedMime || "audio/webm";
    const blob = new Blob(chunks, {{ type: mime }});
    const spoke = activeTurnHeardSpeech;
    const peakRms = activeTurnPeakRms;
    const manualStop = activeTurnManualStop;
    stopCurrentRecorder(false);
    if (sessionMode === "stopped") return;
    // Near-field proximity gate right on the phone: drop distant room/TV clips BEFORE uploading!
    if (!spoke || blob.size < 450 || (!manualStop && micAnalyser && peakRms < minNearPeakRms)) {{
      scheduleListenLoop(180);
      return;
    }}
    await sendVoiceAudio(blob, mime);
  }};

  try {{
    rec.start(200);
  }} catch (_) {{
    stopCurrentRecorder(true);
    scheduleListenLoop(450);
    return;
  }}

  // Live reactive orb aura + Near-Field Proximity VAD:
  // - Bandpass-filtered analyser strips <115 Hz hum/fan and >3800 Hz hiss BEFORE measuring RMS.
  // - Higher near-field RMS floor (0.030) + 3.0x SNR margin + 100ms onset + adaptive room ceiling (0.080)
  //   ignores far-field TV/YouTube/laptop speakers while snapping cleanly onto voice near the phone!
  const silenceStopMs = (isPromptCollect || isFieldDictation) ? 1400 : (isPromptConfirm ? 900 : 650);
  const maxAfterSpeechMs = (isPromptCollect || isFieldDictation) ? 12000 : 3200;
  const minSpeechFloor = isStandby ? 0.030 : 0.020;
  const snrFactor = isStandby ? 3.0 : 2.3;
  const minFramesToTrigger = isStandby ? 6 : 4;
  const srHz = (playbackAudioCtx && playbackAudioCtx.sampleRate) ? playbackAudioCtx.sampleRate : 48000;
  const binHz = srHz / (micAnalyser ? micAnalyser.fftSize : 512);
  const loVoiceBin = Math.max(1, Math.floor(300 / binHz));
  const hiVoiceBin = Math.min((micFreqBuf ? micFreqBuf.length - 1 : 255), Math.ceil(3400 / binHz));

  const armSpeechHardStop = () => {{
    if (recordTimeout) clearTimeout(recordTimeout);
    recordTimeout = setTimeout(() => {{
      if (activeRecorder && activeRecorder.state === "recording") activeRecorder.stop();
    }}, maxAfterSpeechMs + 450);
  }};

  if (micAnalyser && micMeterBuf) {{
    let silenceStart = 0;
    let speechStartedAt = 0;
    let peakSpeechRms = 0;
    let voiceFrames = 0;
    const tick = () => {{
      if (!isRecordingTurn || !micAnalyser) return;
      micAnalyser.getByteTimeDomainData(micMeterBuf);
      let sum = 0;
      for (let i = 0; i < micMeterBuf.length; i++) {{
        const v = (micMeterBuf[i] - 128) / 128;
        sum += v * v;
      }}
      const rms = Math.sqrt(sum / micMeterBuf.length);
      const scale = 1 + Math.min(0.32, rms * 3.1);
      document.getElementById("orbAura").style.transform = "scale(" + scale.toFixed(2) + ")";

      // Check speech-band energy ratio (300–3400 Hz vs rest) to reject low rumble / sharp hiss
      let speechDominant = true;
      if (micFreqBuf) {{
        micAnalyser.getByteFrequencyData(micFreqBuf);
        let voiceEnergy = 0;
        let totalEnergy = 1;
        for (let b = 0; b < micFreqBuf.length; b++) {{
          const mag = micFreqBuf[b];
          totalEnergy += mag;
          if (b >= loVoiceBin && b <= hiVoiceBin) voiceEnergy += mag;
        }}
        speechDominant = (voiceEnergy / totalEnergy) >= 0.40;
      }}

      const triggerThresh = Math.min(0.145, Math.max(minSpeechFloor, rollingNoiseFloor * snrFactor));
      const holdThresh = activeTurnHeardSpeech
        ? Math.max(triggerThresh * 0.78, peakSpeechRms * 0.34)
        : triggerThresh;
      const now = performance.now();

      if (rms > holdThresh && speechDominant) {{
        voiceFrames = Math.min(18, voiceFrames + 1);
        if (voiceFrames >= minFramesToTrigger) {{
          if (!activeTurnHeardSpeech) {{
            activeTurnHeardSpeech = true;
            speechStartedAt = now;
            peakSpeechRms = rms;
            activeTurnPeakRms = rms;
            armSpeechHardStop();
          }} else if (rms > peakSpeechRms) {{
            peakSpeechRms = rms;
            if (rms > activeTurnPeakRms) activeTurnPeakRms = rms;
          }}
          if (promptMode === "collecting") lastPromptSpeechTs = Date.now();
          silenceStart = 0;
        }}
      }} else {{
        voiceFrames = Math.max(0, voiceFrames - 1);
        // Adapt noise floor smoothly to room music/TV so near-field voice stays cleanly separated
        if (!activeTurnHeardSpeech) {{
          if (rms < rollingNoiseFloor) {{
            rollingNoiseFloor = rollingNoiseFloor * 0.85 + rms * 0.15;
          }} else if (rms < triggerThresh * 1.15) {{
            rollingNoiseFloor = rollingNoiseFloor * 0.96 + rms * 0.04;
          }}
          rollingNoiseFloor = Math.max(0.005, Math.min(0.080, rollingNoiseFloor));
        }}
        if (activeTurnHeardSpeech) {{
          if (!silenceStart) silenceStart = now;
          else if (
            (now - silenceStart > silenceStopMs || (speechStartedAt && (now - speechStartedAt) > maxAfterSpeechMs))
            && activeRecorder && activeRecorder.state === "recording"
          ) {{
            activeRecorder.stop();
            return;
          }}
        }}
      }}
      silenceRaf = requestAnimationFrame(tick);
    }};
    silenceRaf = requestAnimationFrame(tick);
  }} else {{
    activeTurnHeardSpeech = true;
  }}

  // Recycle silent buffers every 2.8s in Standby (0 bytes uploaded!) so clips never carry 4-5s of dead silence
  recordTimeout = setTimeout(() => {{
    if (activeRecorder && activeRecorder.state === "recording") activeRecorder.stop();
  }}, (isPromptCollect || isFieldDictation) ? 14000 : 2800);
}}

async function sendVoiceAudio(blob, mime) {{
  const wasStandby = (promptMode === "idle" && !expectingLongSpeech);
  isThinking = true;
  if (promptMode === "confirming") {{
    setVisualState("thinking", "⏳", assistantName + " is checking...", "");
  }} else if (wasStandby) {{
    document.getElementById("stateSub").textContent = "Checking command...";
  }}
  try {{
    const res = await fetch("/api/voice", {{
      method: "POST",
      headers: authHeaders({{
        "Content-Type": mime,
        "X-DeeDee-Standby": wasStandby ? "1" : "0",
        "X-DeeDee-Defer": "1",
        "X-DeeDee-Strict": "1",
        "X-DeeDee-Prompt-Mode": "multi",
        "X-DeeDee-Inline-TTS": "1"
      }}),
      body: blob
    }});
    const data = await res.json();
    isThinking = false;
    handleTurnResult(data, wasStandby);
  }} catch (_) {{
    isThinking = false;
    if (sessionMode !== "stopped") scheduleListenLoop(600);
  }}
}}

async function finalizePromptOnIdle() {{
  if (promptMode !== "collecting" || !promptHasText || isThinking || isSpeaking) return;
  stopCurrentRecorder(true);
  isThinking = true;
  setVisualState("thinking", "⏳", "Wrapping up prompt...", "");
  try {{
    const res = await fetch("/api/prompt_idle", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: "{{}}"
    }});
    const data = await res.json();
    isThinking = false;
    handleTurnResult(data, false);
  }} catch (_) {{
    isThinking = false;
    if (sessionMode !== "stopped") scheduleListenLoop(500);
  }}
}}

async function sendDirectControl(cmd) {{
  unlockWebAudio();
  stopCurrentRecorder(true);
  stopSpeaking();
  isThinking = true;
  setVisualState("thinking", "⏳", "Working...", "");
  try {{
    const res = await fetch("/api/command", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: JSON.stringify({{ text: cmd, require_wake_word: false, defer_execution: true, strict_keywords: false }})
    }});
    const data = await res.json();
    isThinking = false;
    handleTurnResult(data, false);
  }} catch (_) {{
    isThinking = false;
    if (sessionMode !== "stopped") scheduleListenLoop(500);
  }}
}}

async function runDeferredAction(actionId) {{
  isThinking = true;
  setVisualState("thinking", "⚡", "Running task on PC...", "");
  try {{
    const res = await fetch("/api/execute", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json", "X-DeeDee-Inline-TTS": "1" }}),
      body: JSON.stringify({{ action_id: actionId }})
    }});
    const execData = await res.json();
    isThinking = false;
    if (execData.status) applyStatusPayload(execData.status);
    if (execData.show_live === true) setLiveScreen(true);
    if (execData.show_live === false) setLiveScreen(false);
    lastActivityTs = Date.now();
    const doneSpeech = (execData.spoken_reply || "").trim();
    if (doneSpeech && sessionMode !== "stopped") {{
      speakAloud(doneSpeech, () => {{
        if (sessionMode === "stopped") return;
        setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
        scheduleListenLoop(140);
      }}, execData.tts_b64 || "");
      return;
    }}
  }} catch (_) {{
    isThinking = false;
  }}
  if (sessionMode !== "stopped") {{
    setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
    scheduleListenLoop(240);
  }}
}}

function handleTurnResult(data, wasStandby) {{
  if (data.status) applyStatusPayload(data.status);
  if (data.show_live === true) setLiveScreen(true);
  if (data.show_live === false) setLiveScreen(false);
  if (data.prompt_mode) promptMode = data.prompt_mode;
  if (data.prompt_has_text !== undefined) promptHasText = !!data.prompt_has_text;

  // Ignored background chatter in strict Standby -> stay completely silent!
  if (data.ignored) {{
    if (promptMode === "idle" && !expectingLongSpeech && sessionMode !== "stopped") {{
      document.getElementById("stateSub").textContent = "Listening only for exact commands";
    }}
    if (sessionMode !== "stopped") scheduleListenLoop(120);
    return;
  }}

  lastActivityTs = Date.now();
  expectingLongSpeech = !!data.expecting_long_speech;
  if (expectingLongSpeech && promptMode === "idle") {{
    fieldDictationDeadline = Date.now() + 35000;
    fieldDictationLabel = (data.action === "await_field_search")
      ? "What should I search?"
      : ((data.action === "await_field_type") ? "What should I type?" : "Listening...");
  }} else {{
    fieldDictationDeadline = 0;
    fieldDictationLabel = "";
  }}

  // Quietly appended a prompt chunk -> reset 15s idle timer and keep listening without interrupting!
  if (data.action === "prompt_append") {{
    promptMode = "collecting";
    promptHasText = true;
    lastPromptSpeechTs = Date.now();
    scheduleListenLoop(120);
    return;
  }}

  const spoken = (data.spoken_reply || "").trim();
  const pendingActionId = data.pending_action_id || "";
  const shouldKeepMic = data.continue_listening !== false && sessionMode !== "stopped";
  const wentToStandby = (data.action === "stop_conversation");

  // SPEAK FIRST, THEN EXECUTE: DeeDee always answers aloud BEFORE running the task on the PC!
  speakAloud(spoken, () => {{
    if (sessionMode === "stopped") return;
    if (wentToStandby) {{
      enterStandby(true);
      return;
    }}
    if (!shouldKeepMic) {{
      enterStopped("Voice engine unavailable on PC");
      return;
    }}
    if (pendingActionId) {{
      runDeferredAction(pendingActionId);
      return;
    }}
    if (promptMode === "collecting") {{
      if (promptHasText) lastPromptSpeechTs = Date.now();
      setVisualState(
        "listening",
        "🎙️",
        "Taking your prompt...",
        promptHasText ? "Say that's all to send now • or pause 15s" : "Speak your prompt • say that's all when done"
      );
    }} else if (promptMode === "confirming") {{
      setVisualState("listening", "🎙️", "Anything else to add?", 'Say "No" to send, "Yes" to add, or "Cancel"');
    }} else if (expectingLongSpeech) {{
      setVisualState("listening", "🎙️", fieldDictationLabel || "Listening...", 'Speak now • or say "Cancel"');
    }} else {{
      sessionMode = "standby";
      setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
    }}
    scheduleListenLoop(140);
  }}, data.tts_b64 || "");
}}

// Supervisor: 15s prompt idle -> ask "anything else to add?"; 3 min Standby idle -> release mic
setInterval(() => {{
  if (sessionMode === "stopped" || isSpeaking || isThinking || document.hidden) return;
  const now = Date.now();

  if (promptMode === "collecting" && promptHasText && lastPromptSpeechTs > 0) {{
    if (activeTurnHeardSpeech) return;
    const elapsed = now - lastPromptSpeechTs;
    const remSec = Math.ceil((PROMPT_IDLE_MS - elapsed) / 1000);
    if (remSec <= 0) {{
      finalizePromptOnIdle();
      return;
    }}
    document.getElementById("stateSub").textContent =
      "Say that's all to send now • auto-asking in " + remSec + "s";
    return;
  }}

  if (promptMode === "idle" && expectingLongSpeech && fieldDictationDeadline > 0 && now >= fieldDictationDeadline) {{
    expectingLongSpeech = false;
    fieldDictationDeadline = 0;
    fieldDictationLabel = "";
    if (!activeTurnHeardSpeech) {{
      stopCurrentRecorder(true);
      setVisualState("standby", "🎙️", "Standby", "Listening only for exact commands");
      scheduleListenLoop(140);
    }}
    return;
  }}

  if (promptMode === "idle" && (now - lastActivityTs) >= STANDBY_IDLE_MS) {{
    enterStopped("Auto-paused after idle • tap orb when ready");
  }}
}}, 1000);

window.addEventListener("pagehide", () => {{
  stopSpeaking();
  releasePersistentMic();
}});

function applyStatusPayload(data) {{
  if (!data) return;
  voiceReadyServer = !!data.voice_ready;
  if (data.assistant_name) {{
    assistantName = data.assistant_name;
    document.getElementById("assistantTitle").textContent = "⚡ " + assistantName;
  }}
  if (data.greeting) {{
    serverGreeting = data.greeting;
  }}
  const dot = document.getElementById("statusDot");
  dot.className = "dot" + (data.busy_action ? " busy" : "");
  const engineTag = data.voice_engine ? (" • " + data.voice_engine) : "";
  const st = data.busy_action ? ("Running " + data.busy_action) : ((data.last_project || "Online") + engineTag);
  document.getElementById("hostSub").textContent = (data.hostname || "PC") + " • " + st;

  const confirmBanner = document.getElementById("confirmBanner");
  if (data.confirm_pending && !data.busy_action) {{
    document.getElementById("confirmText").textContent =
      '⚠️ Say "confirm" or tap below (' + Math.max(0, Math.ceil(data.confirm_remaining_sec || 0)) + "s left)";
    confirmBanner.style.display = "block";
  }} else {{
    confirmBanner.style.display = "none";
  }}
  document.getElementById("cancelBanner").style.display = (data.busy_action === "Rest Well") ? "block" : "none";
}}

async function refreshStatus() {{
  try {{
    const res = await fetch("/api/status", {{ headers: authHeaders() }});
    if (res.status === 401 || res.status === 403) {{
      document.getElementById("statusDot").className = "dot err";
      document.getElementById("hostSub").textContent = "Reopen from Telegram";
      enterStopped("Session expired — reopen from Telegram");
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
    lastScreenEtag = "";
    captureScreenOnce();
    liveTimer = setInterval(() => {{
      if (!document.hidden && liveScreenOn) captureScreenOnce();
    }}, 2500);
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
    const hdrs = authHeaders(lastScreenEtag ? {{ "If-None-Match": lastScreenEtag }} : {{}});
    const res = await fetch("/api/screen?fmt=jpeg&t=" + Date.now(), {{ headers: hdrs }});
    if (res.status === 304) {{
      document.getElementById("screenClock").textContent = new Date().toLocaleTimeString();
      return;
    }}
    if (!res.ok) {{
      let msg = "Screen unavailable";
      try {{ msg = (await res.json()).error || msg; }} catch (_) {{}}
      placeholder.textContent = msg;
      placeholder.style.display = "block";
      img.style.display = "none";
      if (res.status === 423) setLiveScreen(false);
      return;
    }}
    const newEtag = res.headers.get("ETag") || "";
    if (newEtag) lastScreenEtag = newEtag;
    const blob = await res.blob();
    const url = URL.createObjectURL(blob);
    img.src = url;
    img.style.display = "block";
    placeholder.style.display = "none";
    if (lastScreenUrl) URL.revokeObjectURL(lastScreenUrl);
    lastScreenUrl = url;
    document.getElementById("screenClock").textContent = new Date().toLocaleTimeString();
  }} catch (_) {{
    placeholder.textContent = "Reconnecting...";
  }} finally {{
    screenInFlight = false;
  }}
}}

refreshStatus();
triggerWarmup();
setInterval(() => {{ if (!document.hidden) refreshStatus(); }}, 6000);
</script>
</body>
</html>
"""
