# KABOOM Suite – Rest Well & Wake Up

A lightweight, safety-first pair of standalone Windows utilities for ending and resuming your workday with a single Desktop shortcut double-click:

- **KABOOM – Rest Well (`KABOOM-RestWell.exe`):** Captures a sanitized workspace snapshot, gracefully closes running user applications with unsaved-work safeguards, cleans safe temporary files, and initiates a 5-second ESC-cancellable Windows shutdown.
- **KABOOM – Wake Up (`KABOOM-WakeUp.exe`):** Reads the latest valid workspace snapshot after Windows starts, checks for already-running apps to avoid duplicates, restores eligible desktop applications and native browser sessions (Chrome, Edge, Firefox), and logs results cleanly.

Neither utility requires Python to be installed, neither runs background services, and neither modifies Windows startup entries.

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

## Known Limitations (Honest Assessment)

No external utility can guarantee 100% lossless restoration for every Windows app without invasive hooks or profile edits. By design, KABOOM prioritizes safety and profile integrity:

- **Mozilla Firefox Session Restore:** Firefox does not provide a command-line `--restore-last-session` flag, and KABOOM intentionally never edits `prefs.js` or `sessionstore.jsonlz4`. When **Settings → General → Startup → "Open previous windows and tabs"** is enabled, Wake Up relies on Firefox's native restore; when disabled, Wake Up falls back to Stage D hybrid recovery using sanitized URLs captured read-only from `recovery.jsonlz4` (excluding Private windows).
- **Chrome / Edge Background Helpers & Startup Boost:** If Microsoft Edge *Startup Boost* or Chrome *"Continue running background apps when Google Chrome is closed"* starts a background process (`--no-startup-window`) after login before Wake Up runs, Chromium's IPC handoff ignores `--restore-last-session`. Wake Up detects this automatically and switches to Stage D hybrid recovery to reopen your captured windows and sanitized tabs regardless of how long you waited. For full native back/forward tab history as well, you can optionally disable **Chrome → Settings → System → "Continue running background apps when Google Chrome is closed"** (or Edge **Startup Boost**).
- **Virtual Desktops (UWP Apps):** Win32 and browser windows on inactive Windows 10/11 Virtual Desktops are discovered via exact `DWM_CLOAKED_SHELL (0x2)`. Packaged UWP apps hosted inside `ApplicationFrameWindow` on inactive Virtual Desktops are conservatively skipped so suspended Windows Store hosts are never targeted.
- **Private / Incognito Windows & In-Page Form State:** Browsers intentionally discard Incognito/InPrivate windows on close; those sessions cannot and should not be restored.
- **Packaged Windows Store / UWP Apps:** Store apps residing directly under `C:\Program Files\WindowsApps\` often block direct `CreateProcess` launches via ACLs. Known safe accessories with App Execution Aliases (`notepad.exe`, `mspaint.exe`, `calc.exe`, `wt.exe`) are mapped automatically; other Store/UWP binaries are honestly marked non-restorable rather than failing with access errors.
- **Transient Interpreters & Elevated Apps:** Script runners/interpreters (`cmd.exe`, `powershell.exe`, `python.exe`, `node.exe`, `java.exe`) and installers are excluded from auto-restore for security. Elevated (Administrator) apps launched by standard non-elevated Wake Up may trigger a UAC prompt or fail to launch (logged cleanly while other apps continue restoring).
- **Window Positions & Internal App State:** KABOOM relaunches applications with safe file/workspace arguments where applicable; multi-monitor window coordinates and unsaved in-memory app state remain managed by each application itself.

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
│   └── wakeup/
│       ├── __main__.py           # `python -m kaboom.wakeup`
│       ├── restorer.py           # Duplicate detection, native browser restore, resilient launcher
│       └── main.py               # KABOOM Wake Up CLI & orchestrator
├── assets/
│   ├── generate_icons.py         # Generates matching multi-res icons (16..256px)
│   ├── rest_well.ico             # Dark tile + glowing crimson-red power icon
│   ├── wake_up.ico               # Dark tile + glowing emerald-green power/restore icon
│   └── kaboom.ico                # Shared KABOOM suite icon
├── specs/
│   ├── rest_well.spec            # PyInstaller spec -> dist/KABOOM-RestWell.exe
│   ├── wake_up.spec              # PyInstaller spec -> dist/KABOOM-WakeUp.exe
│   ├── version_rest_well.txt     # Windows EXE version info (Rest Well)
│   └── version_wake_up.txt       # Windows EXE version info (Wake Up)
├── tests/
│   ├── test_kaboom.py            # Rest Well safety, Win32, temp cleanup, countdown tests
│   ├── test_wakeup.py            # Snapshot, sanitization, browser, duplicate, resilience tests
│   ├── test_stage_ab.py          # Browser exit, Virtual Desktop, backup, correlation & lock tests
│   └── test_stage_cd.py          # Multi-window IDE, Chromium SNSS, Firefox mozLz4 & hybrid tests
├── dist/                         # Generated locally by build.ps1 (git-ignored)
│   ├── KABOOM-RestWell.exe       # Standalone Rest Well executable
│   └── KABOOM-WakeUp.exe         # Standalone Wake Up executable
├── build.ps1                     # Builds both standalone executables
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

### 3. Build Both Standalone Executables (and Desktop Shortcuts)
```powershell
# Build both KABOOM-RestWell.exe and KABOOM-WakeUp.exe
powershell -ExecutionPolicy Bypass -File .\build.ps1

# Build both executables AND create/refresh both Desktop shortcuts
powershell -ExecutionPolicy Bypass -File .\build.ps1 -CreateShortcuts

# Build only one target if desired
powershell -ExecutionPolicy Bypass -File .\build.ps1 -Target WakeUp
```

### 4. Create or Refresh Desktop Shortcuts Separately
```powershell
powershell -ExecutionPolicy Bypass -File .\create_shortcuts.ps1
```

### 5. Run Full Automated Test Suite
```powershell
python -m unittest discover -s tests -v
```
