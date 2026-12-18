# KABOOM Suite – Rest Well, Wake Up & Remote

A lightweight, safety-first trio of standalone Windows utilities for ending, resuming, and remotely controlling your workday:

- **KABOOM – Rest Well (`KABOOM-RestWell.exe`):** Captures a sanitized workspace snapshot, gracefully closes running user applications with unsaved-work safeguards, cleans safe temporary files, and initiates a 5-second ESC-cancellable Windows shutdown.
- **KABOOM – Wake Up (`KABOOM-WakeUp.exe`):** Reads the latest valid workspace snapshot after Windows starts, checks for already-running apps to avoid duplicates, restores eligible desktop applications and native/hybrid browser sessions (Chrome, Edge, Firefox), and logs results cleanly.
- **KABOOM – Remote (`KABOOM-Remote.exe`):** Optional, zero-extra-dependency **Telegram Bot** phone remote control with tap-to-run inline buttons (**🔴 Rest Well**, **🟢 Wake Up**, **📊 Status**, **🧪 Dry Run**), strict single-owner private-chat pairing, 2-step shutdown confirmation with live cancel, and optional per-user Windows login auto-start that notifies you when your PC comes online.

None of the utilities require Python to be installed at runtime. Rest Well and Wake Up never run background services or touch Windows startup; Remote runs only when launched (or when you opt into per-user login auto-start during `--setup`).

---

## 1. KABOOM – Rest Well

### Workflow
1. **Workspace Snapshot Capture (Pre-Close):**
   - Inspects running user applications *before* sending close signals.
   - Records a stable per-run UUID `snapshot_id`, captured PIDs, executable paths, sanitized safe launch arguments, working directories, native browser restoration metadata, and ISO-8601 timestamp.
   - Validates and writes atomically (nonce temp file + `fsync` + `os.replace`) to `%LOCALAPPDATA%\KABOOM\snapshots\workspace_snapshot.json`, rotating the previous valid snapshot to `.prev.json` (durable `fsync`ed copy) only on the first successful write of each run so post-close updates preserve the prior run's backup and failed writes never corrupt primary or `.prev.json`.
   - **Privacy & Security:** Never stores passwords, API keys, auth tokens, JWTs, `.env`/`.pem`/credential files, cookies, private/incognito browsing windows, or raw browser profile contents. Optional Stage C session capture reads browser session files strictly read-only, retains only sanitized `http://`/`https://` tab URLs (stripping embedded credentials, sensitive query parameters, and OAuth fragments), and never logs URLs.
2. **Safe Application Management:**
   - Detects visible top-level user windows via Win32 `EnumWindows` paired with `psutil`, including Win32/browser windows on inactive Windows 10/11 Virtual Desktops (exact `DWM_CLOAKED_SHELL` bitmask `0x2`) while still filtering hidden, tool, `DWM_CLOAKED_APP`, `DWM_CLOAKED_INHERITED`, combined-cloak, and Shell/UWP host windows.
   - Sends non-blocking `WM_CLOSE` first so browsers flush sessions cleanly and apps save state normally.
   - Tracks original process identity (`PID` + `create_time`) through the full grace timeout to guard against PID reuse, distinguishes real process exit from windows closing while a background browser process stays alive (`windows_closed_process_alive`) or becomes `inaccessible`, never force-terminates lingering browser processes, and re-verifies `create_time` before terminating non-editor/non-browser apps.
   - Multi-layer OS protection never terminates kernel/Session `0` processes, `SYSTEM`/`LOCAL SERVICE`/`NETWORK SERVICE` accounts, active Windows Services (`psutil.win_service_iter()`), essential Windows/shell/security/driver processes, `System32`/`Windows Defender` binaries, or KABOOM's own console/Windows Terminal host.
   - **Unsaved-Work & Multi-Window IDE Safeguards:** Never force-kills document editors/IDEs (including `Antigravity IDE.exe`, VS Code, Cursor, Windsurf)/creative apps, apps with dirty title markers (`*`, `●`, `[Modified]`, etc.), browsers that remain open, or any app that opens a modal save/confirmation dialog (or disables its main window) after `WM_CLOSE`. Multi-window Electron/VS Code IDEs are deferred to planned Windows shutdown (`ExitWindowsEx`) so they perform an app-wide quit and preserve all open windows instead of dropping earlier windows from sequential `WM_CLOSE`.
   - **Stage C Read-Only Browser Session Capture & Post-Close Update:** After browsers flush/close their windows, performs a strictly read-only capture of open windows/tabs from Chromium `SNSS` (`Sessions/Session_*`) and Firefox `recovery.jsonlz4` / `sessionstore.jsonlz4` (pure Python, zero extra dependencies, excluding Private/Incognito windows and sanitizing URLs) and atomically updates the snapshot using deterministic multi-pass correlation (exact PID → unambiguous executable path → strict name fallback, marking unresolved duplicates `"ambiguous"` rather than guessing) without replacing `.prev.json`.
3. **Safe Temporary File Cleanup:**
   - Cleans verified **Current User Temp** (`%TEMP%`) and **Windows Temp** (`%SystemRoot%\Temp`).
   - Skips locked files and inaccessible directories cleanly.
   - Never deletes personal folders or browser profiles, never follows symlinks or NTFS junctions (`FILE_ATTRIBUTE_REPARSE_POINT`), and protects KABOOM's own PyInstaller `_MEI*` runtime folder, logs, and snapshots.
4. **5-Second Shutdown Countdown:**
   - Live 5-second countdown with instant **`ESC`** cancellation.
   - Initiates clean, planned Windows shutdown via Win32 `ExitWindowsEx(EWX_SHUTDOWN | EWX_POWEROFF)` with `SeShutdownPrivilege` (falling back to `shutdown.exe /s /t 0`, without `/f`, so Windows continues respecting open unsaved-work prompts).

---

## 2. KABOOM – Wake Up

### Workflow
1. **Snapshot Validation:** Loads and strictly validates `%LOCALAPPDATA%\KABOOM\snapshots\workspace_snapshot.json` (backward-compatible with legacy schema v1 snapshots without `snapshot_id`). If missing or corrupted, reports a clear message and exits safely without launching anything.
2. **Duplicate Execution & Rapid-Repeat Protection:** Acquires a Windows kernel-managed Named Mutex (`Local\KABOOM_WakeUp_<hash>`) paired with a token-verified `.wake_up.lock` file so simultaneous double-clicks cannot launch apps twice (automatically recovering dead/corrupt locks without expiring verified live restores), plus a 10-second rapid-repeat cooldown (`.wake_up.last.json`) backed by monotonic system uptime (`GetTickCount64`) so backward clock adjustments don't bypass it and Windows reboots clear it.
3. **Duplicate Instance Prevention & Safe Browser Diagnostics:** Inspects active processes and visible windows in the current Windows user session (matching visible Chromium browsers per `--user-data-dir`, with a conservative fallback when a visible browser's command line is inaccessible) and logs allowlisted, non-sensitive background browser diagnostics (redacting custom profile/user-data paths and never logging URLs, cookies, or tokens).
4. **Hybrid Browser Session Restoration (Native + Stage D Fallback):**
   - **Google Chrome & Microsoft Edge (plus Brave/Vivaldi/Opera/Arc):** Uses native `--restore-last-session` on clean single-window cold boots to preserve full tab history and groups. Automatically switches to **Stage D hybrid recovery** (`--new-window` with Stage C sanitized tab URLs, chunked safely under Windows command-line limits and redacted from logs) whenever a background helper (`--no-startup-window` / Startup Boost) is already running or multiple browser windows were captured. Never modifies browser profile files.
   - **Mozilla Firefox:** Preserves safe profile flags (`-P <name>` or `--profile <path>`) without modifying `prefs.js` or `sessionstore.jsonlz4`. Performs a read-only check of `browser.startup.page`: relies on native startup when enabled, and automatically uses Stage D hybrid recovery from `recovery.jsonlz4` when native auto-restore is disabled.
5. **Resilient Desktop App Restoration:** Re-validates executable existence, safe arguments (omitting any file paths deleted since shutdown), and working directories (falling back to the executable folder if moved). Each app launch is isolated so one failure never stops remaining apps from restoring.
6. **Lightweight Logging:** Writes rotating logs (`256 KB` × 3 backups) to `%LOCALAPPDATA%\KABOOM\logs\wake_up.log` (and Rest Well writes to `%LOCALAPPDATA%\KABOOM\logs\rest_well.log`).

---

## 3. KABOOM – Remote (Telegram Bot Phone Control)

Control **Rest Well** and **Wake Up** directly from your phone over Wi-Fi or mobile data with zero port forwarding, zero inbound firewall ports, and zero extra Python dependencies (pure-stdlib HTTPS long-polling to Telegram).

### Security & Safety Design
1. **Strict Single-Owner Lock:** Paired once via a cryptographically random 6-digit one-time `/pair <code>` sent in a **private DM**. Every incoming Telegram update is strictly verified against `chat.type == "private"`, `authorized_user_id`, and `authorized_chat_id` — all other users, groups, and channels are silently ignored.
2. **Local-Only Secrets & Privacy:** Bot token and owner IDs are stored strictly locally in `%LOCALAPPDATA%\KABOOM\remote_config.json` (git-ignored, never committed). Bot tokens are scrubbed from all errors and logs (`remote.log`). Browser URLs and sensitive paths are **never** transmitted to Telegram — only app names, counts, and status summaries.
3. **Offline & Accidental-Tap Protection:**
   - Flushes stale offline updates (`offset=-1, timeout=0`) on every boot so an old tap while the PC was off can never fire later.
   - **🔴 Rest Well** always requires a 2-step **✅ Confirm Rest Well** tap with a single-use 30-second expiring nonce, followed by a live **🛑 Cancel Shutdown** button (plus laptop `ESC` cancellation) during the countdown.
   - Acquires a single-instance Windows Named Mutex (`Local\KABOOM_Remote_Singleton`) so multiple instances never collide on Telegram `getUpdates`.
4. **Delayed Low-Impact Auto-Start & Windows Efficiency Mode:** During `--setup` (or via `--install-autostart`), you can optionally register a per-user **Windows Task Scheduler** job (`KABOOMRemote`, zero admin needed) with a **45-second logon delay** (configurable via `--startup-delay`), battery-friendly settings, unlimited runtime, and Below-Normal priority (`Priority=7`) — falling back cleanly to `HKCU\...\Run --startup-delay 45` if Task Scheduler is restricted. While idle in `--background`, `KABOOM-Remote` enables **Windows EcoQoS Efficiency Mode + Below-Normal priority** and trims its idle RAM working set (`SetProcessWorkingSetSize`), then automatically launches restored apps at full `NORMAL_PRIORITY_CLASS` when you tap **🟢 Wake Up**. Once Windows and Wi-Fi settle after boot, it pings Telegram with **`🟢 <PC-Name> is online!`** plus instant tap buttons.

### First-Time Setup (~1 Minute)
1. In Telegram, message **`@BotFather`** → send `/newbot` → pick a name and username ending in `bot` → copy the HTTP API token.
2. Run `.\dist\KABOOM-Remote.exe --setup` on your PC, paste the token, and send the displayed 6-digit `/pair <code>` to your new bot in a private chat.
3. Choose whether to enable delayed Windows login auto-start (`Y/n`). Your phone immediately receives the control buttons.

### Voice Command Upgrade ("DeeDee" — 100% Local Zero-API-Key Whisper + Optional Groq)
Speak naturally with **DeeDee** in **English or Taglish** — e.g., *"DeeDee, open another Antigravity window"*, *"Now open the project folder named trackqa"*, *"DeeDee, rest well na"*, *"DeeDee, wake up"*, or *"DeeDee, cancel!"*:
- **100% Local Zero-API-Key Default (`LocalWhisperTranscriber`):** When `faster-whisper` is installed in Python (`pip install faster-whisper`), `KABOOM-Remote` automatically runs a lazy on-demand local `base` (int8) speech worker with **zero API keys, zero signups, and zero cloud uploads**. The worker only spawns when you actually speak, transcribes warm turns in ~1.5s using in-memory PyAV decoding (zero `ffmpeg`), and **automatically unloads after 90 seconds of idle** so background RAM drops right back to ~10 MB.
- **Optional Groq Cloud Upgrade (`--setup-voice`):** If you prefer cloud transcription (`whisper-large-v3-turbo`) or open-ended Groq Llama 3.3 Q&A, you can optionally run `.\dist\KABOOM-Remote.exe --setup-voice` to connect a free Groq API key (hot-reloads automatically).
- **Voice Safety:** Destructive actions like **Rest Well** always require confirmation (tap **✅ Confirm** OR reply **"confirm" / "oo" / "sige"** within 30s), and **"cancel" / "wag"** takes highest precedence over shutdown. Voice notes are strictly authorized to the single owner and size/duration-capped (`5 MB` / `120s`).
- **Extensible Architecture:** Built around a pluggable `VoiceTranscriber` (`voice.py`) and multi-step `IntentPlan` / `ActionStep` router (`intents.py`).

### On-Demand Live Visual Monitoring (`📸 Screen` / `👁️ Live View`)
Verify what your PC is doing right from Telegram whenever you want — with **0% idle CPU/RAM** when off and **zero screenshot files written to disk**:
- **Spam-Free Live Screen Card:** Uses Telegram `editMessageMedia` to refresh a **single photo message in-place** every ~2.5s (auto-pauses after ~60s, or tap **`⏹️ Stop Live View`** anytime).
- **Show While Operating:** Say *"DeeDee, wake up and show me while doing it"* / *"pakita habang ginagawa"* to watch apps launch live, or toggle persistent mode with *"DeeDee, can you show while doing it?"* (ON) and *"DeeDee, stop live screen"* / *"wag na ipakita"* (OFF).
- **Pure-Stdlib DPI-Aware Capture:** Uses Win32 GDI `StretchBlt` (`HALFTONE`, 1280px HD, `SetProcessDpiAwarenessContext`) + stdlib `zlib` PNG encoding strictly in memory (`screen.py`), detects locked/asleep desktops cleanly, and trims RAM back to idle afterwards.

### Two-Way Conversational DeeDee Assistant HUD (`🎤 Open DeeDee HUD`)
When `cloudflared` (Cloudflare Quick Tunnel) is available on your PC, `KABOOM-Remote` automatically hosts a localhost-only mobile HUD (`127.0.0.1`) tunneled over HTTPS and pins a permanent **`🎤 DeeDee`** button right inside your Telegram chat bar (`setChatMenuButton`) + top menu button:
- **Pure Voice-First Assistant Flow (`webapp_ui.py` + `tts.py`):** Zero chat walls or typing boxes. Tap the glowing orb **once** to unlock both audio playback (persistent Web Audio `AudioContext.decodeAudioData` for guaranteed audible Windows `Microsoft Zira` `/api/tts` WAV voice in Android/iOS Telegram WebViews) and a **single persistent microphone stream** (zero repeated mic permission popups between turns!). DeeDee greets you aloud right away, handles continuous multi-turn requests, drops quietly into **Standby** on goodbye (*"That's all"* / *"Bye DeeDee"*) or 30s idle while listening for `"DeeDee"` on the same open stream, and releases the mic after 90s deep idle.
- **Program Assistant Actions (`desktop_actions.py` + `assistant.py`):**
  - Open allowlisted desktop apps & new IDE windows (*"DeeDee, can you open another Antigravity window?"*).
  - Fuzzy-find & open local project folders (*"Now open the project folder named trackqa"*).
  - Focus the active IDE window, open the AI chat panel (`Ctrl+L`, configurable), paste Unicode prompts, and submit (*"Open AI chat panel and type this prompt '...'"*).
  - Conversational Q&A and multi-turn memory powered by **Groq Llama 3.3** (`llama-3.3-70b-versatile`, same free Groq key) with natural offline conversational fallback and strict action allowlisting.
- **Smooth Live Screen Card:** Built-in ~1.3s HD screen feed right above the conversation, toggled on/off with one tap or automatically opened whenever you say *"show while doing it"*.
- **Ironclad Security:** Localhost loopback only; every `/api/*` endpoint requires either Telegram's cryptographic HMAC-SHA256 `X-Telegram-Init-Data` signature matching your exact `authorized_user_id` or the per-boot 256-bit Bearer token passed in the private DM `#token=` fragment. Disable anytime with `--no-webapp`.

---

## Known Limitations (Honest Assessment)

No external utility can guarantee 100% lossless restoration for every Windows app without invasive hooks or profile edits. By design, KABOOM prioritizes safety and profile integrity:

- **Mozilla Firefox Session Restore:** Firefox does not provide a command-line `--restore-last-session` flag, and KABOOM intentionally never edits `prefs.js` or `sessionstore.jsonlz4`. When **Settings → General → Startup → "Open previous windows and tabs"** is enabled, Wake Up relies on Firefox's native restore; when disabled, Wake Up falls back to Stage D hybrid recovery using sanitized URLs captured read-only from `recovery.jsonlz4` (excluding Private windows).
- **Chrome / Edge Background Helpers & Startup Boost:** If Microsoft Edge *Startup Boost* or Chrome *"Continue running background apps when Google Chrome is closed"* starts a background process (`--no-startup-window`) after login before Wake Up runs, Chromium's IPC handoff ignores `--restore-last-session`. Wake Up detects this automatically and switches to Stage D hybrid recovery to reopen your captured windows and sanitized tabs regardless of how long you waited. For full native back/forward tab history as well, you can optionally disable **Chrome → Settings → System → "Continue running background apps when Google Chrome is closed"** (or Edge **Startup Boost**).
- **Virtual Desktops (UWP Apps):** Win32 and browser windows on inactive Windows 10/11 Virtual Desktops are discovered via exact `DWM_CLOAKED_SHELL (0x2)`. Packaged UWP apps hosted inside `ApplicationFrameWindow` on inactive Virtual Desktops are conservatively skipped so suspended Windows Store hosts are never targeted.
- **Private / Incognito Windows & In-Page Form State:** Browsers intentionally discard Incognito/InPrivate windows on close; those sessions cannot and should not be restored.
- **Packaged Windows Store / UWP Apps:** Store apps residing directly under `C:\Program Files\WindowsApps\` often block direct `CreateProcess` launches via ACLs. Known safe accessories with App Execution Aliases (`notepad.exe`, `mspaint.exe`, `calc.exe`, `wt.exe`) are mapped automatically; other Store/UWP binaries are honestly marked non-restorable rather than failing with access errors.
- **Transient Interpreters & Elevated Apps:** Script runners/interpreters (`cmd.exe`, `powershell.exe`, `python.exe`, `node.exe`, `java.exe`) and installers are excluded from auto-restore for security. Elevated (Administrator) apps launched by standard non-elevated Wake Up may trigger a UAC prompt or fail to launch (logged cleanly while other apps continue restoring).
- **Window Positions & Internal App State:** KABOOM relaunches applications with safe file/workspace arguments where applicable; multi-monitor window coordinates and unsaved in-memory app state remain managed by each application itself.
- **Remote Control When PC Is Powered Off:** When Windows is completely shut down, no software agent on the PC is running, so Telegram buttons cannot physically power the machine back on (powering on a shutdown PC requires hardware Wake-on-LAN / BIOS configuration). Once you press the power button and sign into Windows, `KABOOM-Remote` (with auto-start enabled) notifies your phone so you can tap **🟢 Wake Up** immediately.

---

## Installation & Quick Usage

### Build Locally From Source
1. Install dependencies and build `dist\KABOOM-RestWell.exe` and `dist\KABOOM-WakeUp.exe` using `build.ps1` (see [Building From Source](#building-from-source) below).
2. Run `powershell -ExecutionPolicy Bypass -File .\create_shortcuts.ps1` (or pass `-CreateShortcuts` to `build.ps1`) to place both shortcuts on your Desktop.

*(You can also run either utility directly from source with `python -m kaboom` or `python -m kaboom.wakeup` after setting `PYTHONPATH=src`.)*

### Desktop Shortcuts (Default)
- Double-click **`KABOOM – Rest Well`** (glowing red power icon) to snapshot, clean up, and shut down Windows.
- Double-click **`KABOOM – Wake Up`** (glowing green power/restore icon) after booting Windows to restore your previous workspace.

### Command-Line Options

```powershell
# --- KABOOM Rest Well ---
.\dist\KABOOM-RestWell.exe --dry-run          # Simulate safely (no snapshot overwrite, no close, no delete, no shutdown)
.\dist\KABOOM-RestWell.exe --no-shutdown      # Capture snapshot, close apps, clean temp, skip shutdown
.\dist\KABOOM-RestWell.exe --countdown 10     # Custom countdown seconds (default: 5)
.\dist\KABOOM-RestWell.exe --no-snapshot      # Skip workspace snapshot capture
.\dist\KABOOM-RestWell.exe --help

# --- KABOOM Wake Up ---
.\dist\KABOOM-WakeUp.exe --dry-run            # Validate snapshot and preview launch plan without launching apps
.\dist\KABOOM-WakeUp.exe --snapshot PATH      # Restore from a specific snapshot file
.\dist\KABOOM-WakeUp.exe --delay 0.5          # Stagger delay between app launches (default: 0.35s)
.\dist\KABOOM-WakeUp.exe --help

# --- KABOOM Remote (Telegram Bot + Voice) ---
.\dist\KABOOM-Remote.exe --setup              # Interactive @BotFather + 6-digit /pair wizard
.\dist\KABOOM-Remote.exe --setup-voice        # Connect free Groq Whisper API key & set wake name (e.g., DeeDee)
.\dist\KABOOM-Remote.exe                      # Run Remote listener in foreground
.\dist\KABOOM-Remote.exe --background         # Run silently in background (Efficiency Mode + RAM trim)
.\dist\KABOOM-Remote.exe --install-autostart  # Enable delayed Task Scheduler auto-start (default 45s logon delay)
.\dist\KABOOM-Remote.exe --install-autostart --startup-delay 60  # Custom logon delay in seconds
.\dist\KABOOM-Remote.exe --uninstall-autostart # Remove auto-start from Task Scheduler & Registry
.\dist\KABOOM-Remote.exe --status-autostart   # Check auto-start method, delay, and command
.\dist\KABOOM-Remote.exe --help
```

---

## Project Structure

```text
KABOOM/
├── src/kaboom/
│   ├── __init__.py               # Suite version & metadata
│   ├── __main__.py               # `python -m kaboom` (Rest Well)
│   ├── main.py                   # KABOOM Rest Well CLI & orchestrator
│   ├── app_manager.py            # User app detection, OS protection, unsaved-work safeguards
│   ├── temp_cleaner.py           # Safe User Temp & Windows Temp cleanup
│   ├── shutdown.py               # 5-second ESC-cancellable countdown & Windows shutdown
│   ├── winapi.py                 # Pure ctypes Win32 bindings (shared)
│   ├── logger.py                 # Lightweight rotating logger (shared)
│   ├── shared/
│   │   ├── paths.py              # Shared %LOCALAPPDATA%\KABOOM paths
│   │   ├── console.py            # Shared ANSI console & exit pause helpers
│   │   ├── browser.py            # Chrome/Edge/Firefox native & hybrid restore planning
│   │   ├── session_extractor.py  # Read-only Chromium SNSS & Firefox mozLz4 session extraction
│   │   └── snapshot.py           # Snapshot schema, arg sanitization, validation, atomic I/O
│   ├── wakeup/
│   │   ├── __main__.py           # `python -m kaboom.wakeup`
│   │   ├── restorer.py           # Duplicate detection, native browser restore, resilient launcher
│   │   └── main.py               # KABOOM Wake Up CLI & orchestrator
│   └── remote/
│       ├── __main__.py           # `python -m kaboom.remote`
│       ├── config.py             # Local-only remote_config.json validation, atomic I/O & secret redaction
│       ├── telegram.py           # Zero-dependency Keep-Alive HTTPS Telegram Bot API & file download client
│       ├── voice.py              # Pluggable VoiceTranscriber: lazy Local Whisper (zero API key) + Groq Whisper
│       ├── screen.py             # Pure-Win32 DPI-aware in-memory PNG screen capture (zero deps)
│       ├── tunnel.py             # Hidden BelowNormal cloudflared HTTPS quick-tunnel supervisor
│       ├── webapp_ui.py          # Pure voice-first mobile DeeDee orb UI (Standby/Wake/TTS/Auto-Idle)
│       ├── tts.py                # Zero-dependency Windows SAPI (Microsoft Zira) in-memory WAV TTS
│       ├── webapp.py             # Localhost-only HMAC/Bearer-authenticated API server for DeeDee HUD
│       ├── desktop_actions.py    # Allowlisted app launcher, project folder finder & IDE AI chat prompt sender
│       ├── assistant.py          # DeeDee two-way conversational brain, multi-turn memory & Groq Llama 3.3
│       ├── intents.py            # Extensible English + Taglish "DeeDee" IntentPlan/ActionStep router
│       ├── controller.py         # Single-owner auth, inline buttons, voice/text dispatch & hot-reload
│       ├── autostart.py          # Delayed Windows Task Scheduler auto-start (+ conhost --headless)
│       └── main.py               # KABOOM Remote CLI, /pair & --setup-voice wizards & daemon entry point
├── assets/
│   ├── generate_icons.py         # Generates matching multi-res icons (16..256px)
│   ├── rest_well.ico             # Dark tile + glowing crimson-red power icon
│   ├── wake_up.ico               # Dark tile + glowing emerald-green power/restore icon
│   └── kaboom.ico                # Shared KABOOM suite icon
├── specs/
│   ├── rest_well.spec            # PyInstaller spec -> dist/KABOOM-RestWell.exe
│   ├── wake_up.spec              # PyInstaller spec -> dist/KABOOM-WakeUp.exe
│   ├── remote.spec               # PyInstaller spec -> dist/KABOOM-Remote.exe
│   ├── version_rest_well.txt     # Windows EXE version info (Rest Well)
│   ├── version_wake_up.txt       # Windows EXE version info (Wake Up)
│   └── version_remote.txt        # Windows EXE version info (Remote)
├── tests/
│   ├── test_kaboom.py            # Rest Well safety, Win32, temp cleanup, countdown tests
│   ├── test_wakeup.py            # Snapshot, sanitization, browser, duplicate, resilience tests
│   ├── test_stage_ab.py          # Browser exit, Virtual Desktop, backup, correlation & lock tests
│   ├── test_stage_cd.py          # Multi-window IDE, Chromium SNSS, Firefox mozLz4 & hybrid tests
│   ├── test_remote.py            # Telegram auth, Keep-Alive, nonce confirm, live cancel & autostart tests
│   ├── test_voice.py             # Groq Whisper STT, DeeDee English/Taglish intents, voice safety & hot-reload tests
│   ├── test_visual.py            # Win32 PNG encoder, multipart photo edit, visual intents & live monitor tests
│   ├── test_webapp.py            # Telegram HMAC initData auth, loopback HUD API, voice upload & tunnel tests
│   └── test_assistant.py         # DeeDee two-way conversation, LLM safety allowlist & desktop/IDE action tests
├── dist/                         # Generated locally by build.ps1 (git-ignored)
│   ├── KABOOM-RestWell.exe       # Standalone Rest Well executable
│   ├── KABOOM-WakeUp.exe         # Standalone Wake Up executable
│   └── KABOOM-Remote.exe         # Standalone Remote Telegram Bot executable
├── build.ps1                     # Builds standalone executables (All / RestWell / WakeUp / Remote)
├── create_shortcuts.ps1          # Creates both Desktop shortcuts
└── requirements.txt              # Minimal dependencies (psutil, pyinstaller)
```

---

## Building From Source

### Prerequisites
- Windows 10 or Windows 11
- Python 3.10+ (build time only — **not** required to run the standalone `.exe` files)
- Core build dependencies (`requirements.txt`): `psutil>=6.0.0`, `pyinstaller>=6.0.0`
- Optional: `pillow` (only required if you choose to regenerate `.ico` files with `assets\generate_icons.py`; pre-generated multi-resolution icons are already included in `assets/`)

### 1. Install Dependencies
```powershell
pip install -r requirements.txt
```

### 2. Regenerate Icons (Optional, Requires Pillow)
```powershell
pip install pillow
python assets\generate_icons.py
```

### 3. Build Standalone Executables (and Desktop Shortcuts)
```powershell
# Build KABOOM-RestWell.exe, KABOOM-WakeUp.exe, and KABOOM-Remote.exe
powershell -ExecutionPolicy Bypass -File .\build.ps1

# Build all executables AND create/refresh Desktop shortcuts
powershell -ExecutionPolicy Bypass -File .\build.ps1 -CreateShortcuts

# Build only one target if desired (RestWell, WakeUp, or Remote)
powershell -ExecutionPolicy Bypass -File .\build.ps1 -Target Remote
```

### 4. Create or Refresh Desktop Shortcuts Separately
```powershell
powershell -ExecutionPolicy Bypass -File .\create_shortcuts.ps1
```

### 5. Run Full Automated Test Suite
```powershell
python -m unittest discover -s tests -v
```
