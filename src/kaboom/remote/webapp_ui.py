"""Pure Voice-First Mobile Assistant UI for DeeDee (KABOOM - Remote).

Designed like a true conversational voice assistant (zero chat walls, zero typing input):
- Standby -> Call "DeeDee" (wake chime + spoken greeting) -> Active back-and-forth
  conversation (audible server `/api/tts` WAV voice with browser SpeechSynthesis fallback,
  echo-safe mic pause while speaking) -> Return to Standby on goodbye ("That's all" /
  "Bye DeeDee") or automatic 30s idle timeout (+ 90s deep mic release to save battery).
- Optional on-demand Live PC Screen card (`👁️ Live` pill or voice "show while doing it").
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
    transition: transform 0.14s ease, background 0.35s ease; pointer-events: none;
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
  /* Stopped / Mic Off */
  .orb-wrap.stopped .orb {{
    background: radial-gradient(circle at 35% 30%, #1d2433, #0b0f18 75%);
    box-shadow: 0 10px 30px rgba(0,0,0,0.55), inset 0 0 0 2px rgba(255,255,255,0.14);
    opacity: 0.85;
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
    <div id="orbWrap" class="orb-wrap standby">
      <div id="orbAura" class="aura"></div>
      <div id="orbRing" class="ring"></div>
      <button id="orbBtn" class="orb" onclick="onOrbTap()" aria-label="Voice control for {safe_name}">🎙️</button>
    </div>
    <div id="stateTitle" class="state-title">Connecting...</div>
    <div id="stateSub" class="state-sub">Call "{safe_name}" to start talking</div>
  </div>

  <div class="footer">
    <button id="modeBtn" class="foot-btn primary" onclick="toggleMicPower()">⏹️ Stop Mic</button>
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
const AWAKE_IDLE_MS = 30000;    // 30s quiet while awake -> return to standby
const STANDBY_IDLE_MS = 90000;  // 90s quiet in standby -> release mic cleanly

let assistantName = "{safe_name}";
let voiceReadyServer = false;
let sessionMode = "standby";
let audioUnlocked = false;
let micActive = false;
let isSpeaking = false;
let isThinking = false;
let lastActivityTs = Date.now();
let startedOnce = false;

// Media & audio handles
let activeRecorder = null;
let activeStream = null;
let activeAudioCtx = null;
let activeSpeechRec = null;
let chimeCtx = null;
let silenceRaf = null;
let recordTimeout = null;
let resumeTimer = null;
let lastTtsUrl = null;

// Live screen handles
let liveScreenOn = false;
let liveTimer = null;
let screenInFlight = false;
let lastScreenUrl = null;

function setVisualState(cls, icon, title, sub) {{
  const wrap = document.getElementById("orbWrap");
  wrap.className = "orb-wrap " + cls;
  document.getElementById("orbBtn").textContent = icon;
  document.getElementById("stateTitle").textContent = title;
  if (sub !== undefined) document.getElementById("stateSub").textContent = sub;
  const mBtn = document.getElementById("modeBtn");
  mBtn.textContent = (sessionMode === "stopped") ? "🎤 Start Mic" : "⏹️ Stop Mic";
}}

function playChime(type) {{
  try {{
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (!Ctx) return;
    if (!chimeCtx) chimeCtx = new Ctx();
    if (chimeCtx.state === "suspended") chimeCtx.resume();
    const now = chimeCtx.currentTime;
    const notes = type === "wake" ? [523.25, 659.25] : [523.25, 392.0];
    notes.forEach((freq, idx) => {{
      const osc = chimeCtx.createOscillator();
      const gain = chimeCtx.createGain();
      osc.type = "sine";
      osc.frequency.setValueAtTime(freq, now + idx * 0.11);
      gain.gain.setValueAtTime(0.0001, now + idx * 0.11);
      gain.gain.exponentialRampToValueAtTime(0.11, now + idx * 0.11 + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + idx * 0.11 + 0.18);
      osc.connect(gain);
      gain.connect(chimeCtx.destination);
      osc.start(now + idx * 0.11);
      osc.stop(now + idx * 0.11 + 0.2);
    }});
  }} catch (_) {{}}
}}

function unlockMobileAudio() {{
  if (audioUnlocked) return;
  audioUnlocked = true;
  try {{
    const player = document.getElementById("ttsPlayer");
    // Tiny silent WAV unlock for iOS/Android autoplay policy on first gesture
    player.src = "data:audio/wav;base64,UklGRigAAABXQVZFZm10IBIAAAABAAEARKwAAIhYAQACABAAAABkYXRhAgAAAAEA";
    player.play().catch(() => {{}});
  }} catch (_) {{}}
  try {{
    const Ctx = window.AudioContext || window.webkitAudioContext;
    if (Ctx && !chimeCtx) chimeCtx = new Ctx();
    if (chimeCtx && chimeCtx.state === "suspended") chimeCtx.resume();
  }} catch (_) {{}}
}}

function cleanupMic() {{
  micActive = false;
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
  document.getElementById("orbAura").style.transform = "scale(1)";
}}

function stopSpeaking() {{
  isSpeaking = false;
  const player = document.getElementById("ttsPlayer");
  try {{ player.pause(); player.currentTime = 0; }} catch (_) {{}}
  if (window.speechSynthesis) {{
    try {{ window.speechSynthesis.cancel(); }} catch (_) {{}}
  }}
}}

async function speakAloud(text, onDone) {{
  const clean = (text || "").trim();
  if (!clean) {{
    if (onDone) onDone();
    return;
  }}

  cleanupMic();
  stopSpeaking();
  isSpeaking = true;
  setVisualState("speaking", "🔊", assistantName + " is speaking", "Tap orb to interrupt");

  let finished = false;
  const finish = () => {{
    if (finished) return;
    finished = true;
    isSpeaking = false;
    lastActivityTs = Date.now();
    if (onDone) onDone();
  }};

  // Primary: server-synthesized Windows Zira WAV (works 100% reliably inside Telegram WebView!)
  try {{
    const res = await fetch("/api/tts", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: JSON.stringify({{ text: clean }})
    }});
    if (res.ok) {{
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      if (lastTtsUrl) URL.revokeObjectURL(lastTtsUrl);
      lastTtsUrl = url;
      const player = document.getElementById("ttsPlayer");
      player.onended = finish;
      player.onerror = () => fallbackBrowserTTS(clean, finish);
      player.src = url;
      const playPromise = player.play();
      if (playPromise !== undefined) {{
        await playPromise;
        return;
      }}
      return;
    }}
  }} catch (_) {{}}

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
    setTimeout(finish, Math.min(16000, Math.max(2500, clean.length * 90)));
    window.speechSynthesis.speak(utt);
  }} catch (_) {{
    setTimeout(finish, 800);
  }}
}}

function scheduleListenLoop(delayMs) {{
  if (resumeTimer) clearTimeout(resumeTimer);
  resumeTimer = setTimeout(() => {{
    resumeTimer = null;
    if (sessionMode !== "stopped" && !micActive && !isSpeaking && !isThinking && !document.hidden) {{
      startListening(true);
    }}
  }}, delayMs);
}}

function enterStandby(withChime) {{
  sessionMode = "standby";
  lastActivityTs = Date.now();
  if (withChime) playChime("sleep");
  setVisualState("standby", "🎙️", "Standby", 'Say "' + assistantName + '" whenever you need me');
  scheduleListenLoop(350);
}}

function enterStopped(reason) {{
  sessionMode = "stopped";
  cleanupMic();
  stopSpeaking();
  setVisualState("stopped", "🎤", "Mic Off", reason || 'Tap orb to talk to ' + assistantName);
}}

function toggleMicPower() {{
  unlockMobileAudio();
  if (sessionMode === "stopped") {{
    sessionMode = "standby";
    lastActivityTs = Date.now();
    startListening(false);
  }} else {{
    enterStopped("Paused — tap orb to resume");
  }}
}}

function onOrbTap() {{
  unlockMobileAudio();
  if (tg && tg.HapticFeedback) {{
    try {{ tg.HapticFeedback.impactOccurred("light"); }} catch (_) {{}}
  }}

  // Interrupt DeeDee mid-sentence so you can speak immediately
  if (isSpeaking) {{
    stopSpeaking();
    sessionMode = "awake";
    lastActivityTs = Date.now();
    startListening(false);
    return;
  }}
  // If stopped or blocked before 1st tap -> wake into Standby listening immediately!
  if (sessionMode === "stopped" || !micActive) {{
    sessionMode = "standby";
    lastActivityTs = Date.now();
    startListening(false);
    return;
  }}
  // If actively recording while awake, finish current utterance early
  if (activeRecorder && activeRecorder.state === "recording") {{
    activeRecorder.stop();
    return;
  }}
  // Tapping orb in Standby manually wakes DeeDee with chime
  if (sessionMode === "standby") {{
    sessionMode = "awake";
    lastActivityTs = Date.now();
    playChime("wake");
    setVisualState("listening", "🎙️", "Listening...", "Go ahead — tell me what you need");
  }}
}}

async function startListening(isAuto) {{
  if (sessionMode === "stopped" || micActive || isSpeaking || isThinking) return;

  const isStandby = sessionMode === "standby";
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;

  // Prefer Groq Whisper server capture when configured; else browser Web Speech API
  if (!voiceReadyServer && SpeechRec) {{
    startBrowserSpeechRec(SpeechRec, isAuto, isStandby);
    return;
  }}
  if (navigator.mediaDevices && navigator.mediaDevices.getUserMedia && window.MediaRecorder) {{
    await startAudioRecorder(isAuto, isStandby);
    return;
  }}
  if (SpeechRec) {{
    startBrowserSpeechRec(SpeechRec, isAuto, isStandby);
    return;
  }}
  enterStopped("Microphone unavailable in this WebView");
}}

function startBrowserSpeechRec(SpeechRec, isAuto, isStandby) {{
  try {{
    const rec = new SpeechRec();
    activeSpeechRec = rec;
    micActive = true;
    rec.lang = "en-US";
    rec.interimResults = false;
    rec.continuous = false;

    if (isStandby) {{
      setVisualState("standby", "🎙️", "Standby", 'Say "' + assistantName + '" to wake me');
    }} else {{
      setVisualState("listening", "🎙️", "Listening...", "Speak your request");
    }}

    let finalText = "";
    rec.onresult = (ev) => {{
      for (let i = ev.resultIndex; i < ev.results.length; i++) {{
        if (ev.results[i].isFinal) finalText += ev.results[i][0].transcript;
      }}
    }};
    rec.onerror = (ev) => {{
      const err = ev.error;
      cleanupMic();
      if (isAuto && (err === "not-allowed" || err === "service-not-allowed")) {{
        setVisualState("stopped", "🎤", "Tap once to activate mic", "Your phone needs 1 tap to unlock hands-free voice");
        return;
      }}
      if (sessionMode !== "stopped") scheduleListenLoop(450);
    }};
    rec.onend = () => {{
      const spoken = finalText.trim();
      cleanupMic();
      if (spoken) {{
        sendVoiceTranscript(spoken);
      }} else if (sessionMode !== "stopped") {{
        scheduleListenLoop(350);
      }}
    }};
    rec.start();
  }} catch (_) {{
    cleanupMic();
    setVisualState("stopped", "🎤", "Tap once to activate mic", "Hands-free voice runs automatically after first tap");
  }}
}}

async function startAudioRecorder(isAuto, isStandby) {{
  try {{
    const stream = await navigator.mediaDevices.getUserMedia({{ audio: true }});
    activeStream = stream;
    micActive = true;
    const chunks = [];

    const mimeCandidates = ["audio/webm;codecs=opus", "audio/webm", "audio/ogg;codecs=opus", "audio/mp4"];
    const pickedMime = mimeCandidates.find(m => MediaRecorder.isTypeSupported && MediaRecorder.isTypeSupported(m)) || "";
    const rec = pickedMime ? new MediaRecorder(stream, {{ mimeType: pickedMime }}) : new MediaRecorder(stream);
    activeRecorder = rec;

    if (isStandby) {{
      setVisualState("standby", "🎙️", "Standby", 'Say "' + assistantName + '" to wake me');
    }} else {{
      setVisualState("listening", "🎙️", "Listening...", "Speak your request");
    }}

    let heardSpeech = false;
    rec.ondataavailable = (ev) => {{ if (ev.data && ev.data.size > 0) chunks.push(ev.data); }};
    rec.onstop = async () => {{
      const mime = rec.mimeType || pickedMime || "audio/webm";
      const blob = new Blob(chunks, {{ type: mime }});
      const spoke = heardSpeech;
      cleanupMic();
      if (!spoke || blob.size < 450) {{
        if (sessionMode !== "stopped") scheduleListenLoop(350);
        return;
      }}
      await sendVoiceAudio(blob, mime);
    }};

    rec.start(200);

    // Live reactive orb aura + smart silence auto-stop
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
        if (!micActive) return;
        analyser.getByteTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i++) {{
          const v = (buf[i] - 128) / 128;
          sum += v * v;
        }}
        const rms = Math.sqrt(sum / buf.length);
        const scale = 1 + Math.min(0.32, rms * 2.4);
        document.getElementById("orbAura").style.transform = "scale(" + scale.toFixed(2) + ")";

        const now = performance.now();
        if (rms > 0.032) {{
          heardSpeech = true;
          silenceStart = 0;
        }} else if (heardSpeech) {{
          if (!silenceStart) silenceStart = now;
          else if (now - silenceStart > 1250 && activeRecorder && activeRecorder.state === "recording") {{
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

    // Cap single turn at 10s (standby) or 14s (awake)
    recordTimeout = setTimeout(() => {{
      if (activeRecorder && activeRecorder.state === "recording") activeRecorder.stop();
    }}, isStandby ? 7500 : 14000);
  }} catch (_) {{
    cleanupMic();
    if (isAuto) {{
      setVisualState("stopped", "🎤", "Tap once to activate mic", "Your phone needs 1 tap to unlock hands-free voice");
    }} else {{
      enterStopped("Allow Microphone permission to talk with " + assistantName);
    }}
  }}
}}

async function sendVoiceAudio(blob, mime) {{
  const wasStandby = (sessionMode === "standby");
  isThinking = true;
  if (!wasStandby) {{
    setVisualState("thinking", "⏳", assistantName + " is thinking...", "");
  }}
  try {{
    const res = await fetch("/api/voice", {{
      method: "POST",
      headers: authHeaders({{
        "Content-Type": mime,
        "X-DeeDee-Standby": wasStandby ? "1" : "0"
      }}),
      body: blob
    }});
    const data = await res.json();
    isThinking = false;
    handleTurnResult(data, wasStandby);
  }} catch (_) {{
    isThinking = false;
    if (sessionMode !== "stopped") scheduleListenLoop(800);
  }}
}}

async function sendVoiceTranscript(text) {{
  const wasStandby = (sessionMode === "standby");
  isThinking = true;
  if (!wasStandby) {{
    setVisualState("thinking", "⏳", assistantName + " is thinking...", "");
  }}
  try {{
    const res = await fetch("/api/command", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: JSON.stringify({{ text, require_wake_word: wasStandby }})
    }});
    const data = await res.json();
    isThinking = false;
    handleTurnResult(data, wasStandby);
  }} catch (_) {{
    isThinking = false;
    if (sessionMode !== "stopped") scheduleListenLoop(800);
  }}
}}

async function sendDirectControl(cmd) {{
  unlockMobileAudio();
  cleanupMic();
  stopSpeaking();
  isThinking = true;
  setVisualState("thinking", "⏳", "Working...", "");
  try {{
    const res = await fetch("/api/command", {{
      method: "POST",
      headers: authHeaders({{ "Content-Type": "application/json" }}),
      body: JSON.stringify({{ text: cmd, require_wake_word: false }})
    }});
    const data = await res.json();
    isThinking = false;
    handleTurnResult(data, false);
  }} catch (_) {{
    isThinking = false;
    scheduleListenLoop(600);
  }}
}}

function handleTurnResult(data, wasStandby) {{
  if (data.status) applyStatusPayload(data.status);
  if (data.show_live === true) setLiveScreen(true);
  if (data.show_live === false) setLiveScreen(false);

  // Ignored background noise during Standby -> stay quietly in Standby!
  if (data.ignored) {{
    if (sessionMode !== "stopped") scheduleListenLoop(250);
    return;
  }}

  lastActivityTs = Date.now();

  // Transitioned from Standby -> Awake!
  if (wasStandby && data.awake) {{
    sessionMode = "awake";
    playChime("wake");
  }} else if (data.awake === false) {{
    sessionMode = "standby";
  }} else if (data.awake === true) {{
    sessionMode = "awake";
  }}

  const spoken = data.spoken_reply || "";
  const shouldKeepMic = data.continue_listening !== false && sessionMode !== "stopped";
  const wentToStandby = (data.action === "stop_conversation");

  speakAloud(spoken, () => {{
    if (wentToStandby) {{
      enterStandby(true);
      return;
    }}
    if (!shouldKeepMic) {{
      enterStopped("Setup Groq voice key once via --setup-voice");
      return;
    }}
    if (sessionMode === "awake") {{
      setVisualState("listening", "🎙️", "Listening...", "Speak your next request");
    }} else {{
      setVisualState("standby", "🎙️", "Standby", 'Say "' + assistantName + '" to wake me');
    }}
    scheduleListenLoop(350);
  }});
}}

// Idle timeout supervisor (30s Awake -> Standby; 90s Standby -> Stop Mic)
setInterval(() => {{
  if (sessionMode === "stopped" || isSpeaking || isThinking || document.hidden) return;
  const idleMs = Date.now() - lastActivityTs;

  if (sessionMode === "awake") {{
    const remSec = Math.ceil((AWAKE_IDLE_MS - idleMs) / 1000);
    if (remSec <= 0) {{
      cleanupMic();
      sessionMode = "standby";
      lastActivityTs = Date.now();
      speakAloud("Going back to standby now. Just call my name whenever you need me.", () => {{
        enterStandby(true);
      }});
      return;
    }}
    if (remSec <= 15 && micActive) {{
      document.getElementById("stateSub").textContent = "Listening • auto-standby in " + remSec + "s";
    }}
  }} else if (sessionMode === "standby") {{
    if (idleMs >= STANDBY_IDLE_MS) {{
      enterStopped("Auto-paused after idle • tap orb when ready");
    }}
  }}
}}, 1000);

function applyStatusPayload(data) {{
  if (!data) return;
  voiceReadyServer = !!data.voice_ready;
  if (data.assistant_name) {{
    assistantName = data.assistant_name;
    document.getElementById("assistantTitle").textContent = "⚡ " + assistantName;
  }}
  const dot = document.getElementById("statusDot");
  dot.className = "dot" + (data.busy_action ? " busy" : "");
  const st = data.busy_action ? ("Running " + data.busy_action) : (data.last_project || "Online");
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

  if (!startedOnce) {{
    startedOnce = true;
    sessionMode = "standby";
    lastActivityTs = Date.now();
    startListening(true);
  }}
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
setInterval(() => {{ if (!document.hidden) refreshStatus(); }}, 2500);
</script>
</body>
</html>
"""
