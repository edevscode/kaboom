"""Zero-dependency Windows Text-to-Speech (WAV) synthesizer for DeeDee's voice.

Synthesizes spoken replies into compact 16 kHz 16-bit mono WAV bytes directly in memory
using Windows built-in `System.Speech` (`Microsoft Zira Desktop` preferred, falling back
to the default installed voice). Guarantees audible voice playback on every mobile
browser and Telegram WebView where client-side `speechSynthesis` may be muted.
"""

from __future__ import annotations

from array import array
import base64
from collections import OrderedDict
import math
import os
import re
import subprocess
import sys
import threading
from typing import Callable, Optional


MAX_TTS_CHARS = 360
_TTS_SAMPLE_RATE = 11025  # Compact 22 KB/s mono WAV (~31% less mobile data than 16 kHz, still crisp on phone speakers)
_TTS_CACHE_MAX_ENTRIES = 32
_EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "]+",
    flags=re.UNICODE,
)


class TTSError(Exception):
    """Raised when server-side speech synthesis fails."""


def sanitize_speech_text(text: str) -> str:
    """Strip emojis, markdown artifacts, and excessive length so TTS sounds natural."""
    clean = _EMOJI_RE.sub(" ", text or "")
    clean = clean.replace("`", "").replace("*", "").replace("#", "")
    clean = re.sub(r"\s+", " ", clean).strip()
    if len(clean) > MAX_TTS_CHARS:
        clean = clean[:MAX_TTS_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:") + "."
    return clean


def _powershell_exe() -> str:
    return os.path.join(
        os.environ.get("SystemRoot", r"C:\Windows"),
        "System32",
        "WindowsPowerShell",
        "v1.0",
        "powershell.exe",
    )


_PS_TTS_SCRIPT = (
    "Add-Type -AssemblyName System.Speech; "
    "$t = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($env:KABOOM_TTS_B64)); "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "try { "
    "  $v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Name -match 'Zira|Aria|Jenny|Eva|Hazel|Susan' } | Select-Object -First 1; "
    "  if ($v) { $s.SelectVoice($v.VoiceInfo.Name) } "
    "} catch {}; "
    "$s.Volume = 100; "
    "$s.Rate = 1; "
    "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(11025, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
    "$ms = New-Object System.IO.MemoryStream; "
    "$s.SetOutputToAudioStream($ms, $fmt); "
    "$s.Speak($t); "
    "$s.Dispose(); "
    "$raw = $ms.ToArray(); $ms.Dispose(); "
    # Write standard 44-byte RIFF/WAVE header around 11.025kHz 16-bit mono PCM
    "$bw = New-Object System.IO.MemoryStream; "
    "$w = New-Object System.IO.BinaryWriter($bw); "
    "$w.Write([System.Text.Encoding]::ASCII.GetBytes('RIFF')); "
    "$w.Write([int](36 + $raw.Length)); "
    "$w.Write([System.Text.Encoding]::ASCII.GetBytes('WAVEfmt ')); "
    "$w.Write([int]16); $w.Write([Int16]1); $w.Write([Int16]1); "
    "$w.Write([int]11025); $w.Write([int]22050); $w.Write([Int16]2); $w.Write([Int16]16); "
    "$w.Write([System.Text.Encoding]::ASCII.GetBytes('data')); "
    "$w.Write([int]$raw.Length); $w.Write($raw); $w.Flush(); "
    "[Console]::Out.Write([Convert]::ToBase64String($bw.ToArray())); "
    "$w.Dispose(); $bw.Dispose()"
)


_PS_WARM_TTS_SCRIPT = (
    "Add-Type -AssemblyName System.Speech; "
    "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
    "try { "
    "  $v = $s.GetInstalledVoices() | Where-Object { $_.Enabled -and $_.VoiceInfo.Name -match 'Zira|Aria|Jenny|Eva|Hazel|Susan' } | Select-Object -First 1; "
    "  if ($v) { $s.SelectVoice($v.VoiceInfo.Name) } "
    "} catch {}; "
    "$s.Volume = 100; "
    "$s.Rate = 1; "
    "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(11025, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
    "[Console]::Out.WriteLine('READY'); [Console]::Out.Flush(); "
    "while ($true) { "
    "  $line = [Console]::In.ReadLine(); "
    "  if ($null -eq $line -or $line -eq 'QUIT') { break }; "
    "  if (-not $line) { continue }; "
    "  try { "
    "    $t = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($line)); "
    "    $ms = New-Object System.IO.MemoryStream; "
    "    $s.SetOutputToAudioStream($ms, $fmt); "
    "    $s.Speak($t); "
    "    $raw = $ms.ToArray(); $ms.Dispose(); "
    "    $bw = New-Object System.IO.MemoryStream; "
    "    $w = New-Object System.IO.BinaryWriter($bw); "
    "    $w.Write([System.Text.Encoding]::ASCII.GetBytes('RIFF')); "
    "    $w.Write([int](36 + $raw.Length)); "
    "    $w.Write([System.Text.Encoding]::ASCII.GetBytes('WAVEfmt ')); "
    "    $w.Write([int]16); $w.Write([Int16]1); $w.Write([Int16]1); "
    "    $w.Write([int]11025); $w.Write([int]22050); $w.Write([Int16]2); $w.Write([Int16]16); "
    "    $w.Write([System.Text.Encoding]::ASCII.GetBytes('data')); "
    "    $w.Write([int]$raw.Length); $w.Write($raw); $w.Flush(); "
    "    [Console]::Out.WriteLine([Convert]::ToBase64String($bw.ToArray())); "
    "    $w.Dispose(); $bw.Dispose(); "
    "  } catch { [Console]::Out.WriteLine('ERR') }; "
    "  [Console]::Out.Flush() "
    "}; "
    "$s.Dispose()"
)


class WarmWindowsTTSWorker:
    """Lazy persistent hidden PowerShell SAPI worker (~15–85ms/reply, auto-unloads on idle)."""

    def __init__(self, idle_timeout_seconds: float = 90.0) -> None:
        self._idle_timeout = max(5.0, float(idle_timeout_seconds))
        self._lock = threading.Lock()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._idle_timer: Optional[threading.Timer] = None

    def _cancel_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_timer_locked(self) -> None:
        self._cancel_timer_locked()
        timer = threading.Timer(self._idle_timeout, self.close)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _terminate_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.stdin is not None:
                try:
                    proc.stdin.write("QUIT\n")
                    proc.stdin.flush()
                except Exception:
                    pass
                try:
                    proc.stdin.close()
                except Exception:
                    pass
        except Exception:
            pass
        try:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=2.0)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _ensure_started_locked(self) -> subprocess.Popen[str]:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc
        self._terminate_locked()
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020
        )
        proc = subprocess.Popen(
            [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _PS_WARM_TTS_SCRIPT],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=creation_flags,
        )
        ready = proc.stdout.readline().strip() if proc.stdout is not None else ""
        if ready != "READY":
            self._proc = proc
            self._terminate_locked()
            raise TTSError("Warm Windows TTS worker failed to start.")
        self._proc = proc
        return proc

    def synthesize_b64(self, text_b64: str) -> str:
        with self._lock:
            self._cancel_timer_locked()
            try:
                proc = self._ensure_started_locked()
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(text_b64 + "\n")
                proc.stdin.flush()
                out = proc.stdout.readline().strip()
            except TTSError:
                raise
            except (OSError, BrokenPipeError, ValueError) as exc:
                self._terminate_locked()
                raise TTSError(f"Warm TTS I/O error: {exc}") from None

            if not out or out == "ERR":
                self._terminate_locked()
                raise TTSError("Warm TTS returned empty/error response.")
            self._arm_timer_locked()
            return out

    def warmup(self) -> bool:
        """Pre-start the warm SAPI TTS worker so the first reply has near-zero latency."""
        with self._lock:
            try:
                self._cancel_timer_locked()
                self._ensure_started_locked()
                self._arm_timer_locked()
                return True
            except Exception:
                return False

    def close(self) -> None:
        with self._lock:
            self._cancel_timer_locked()
            self._terminate_locked()


_DEFAULT_WARM_TTS = WarmWindowsTTSWorker(idle_timeout_seconds=300.0)
_TTS_CACHE_LOCK = threading.Lock()
_TTS_CACHE: "OrderedDict[str, bytes]" = OrderedDict()


def warmup_tts_worker() -> bool:
    """Pre-start the shared warm Windows TTS worker."""
    return _DEFAULT_WARM_TTS.warmup()


def close_tts_worker() -> None:
    """Terminate the shared lazy warm Windows TTS worker if running."""
    _DEFAULT_WARM_TTS.close()


def _default_run_tts(text_b64: str, timeout: float) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["KABOOM_TTS_B64"] = text_b64
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(
        [_powershell_exe(), "-NoProfile", "-NonInteractive", "-Command", _PS_TTS_SCRIPT],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
        creationflags=creation_flags,
    )


def normalize_wav_loudness(
    wav_bytes: bytes,
    target_rms: float = 0.44,
    max_gain: float = 8.5,
) -> bytes:
    """Master quiet Windows SAPI 16-bit PCM WAV to loud, crisp broadcast vocal level (~-7 dBFS RMS).

    Pure Python stdlib (`array('h')`):
    1. 140 Hz high-pass removes sub-bass mud that wastes phone speaker headroom.
    2. Subtle vocal presence pre-emphasis boosts 2-4 kHz intelligibility for tiny mobile speakers.
    3. Boosts active speech RMS to ~-7 dBFS (`0.44`) through a smooth `tanh` soft-knee limiter
       (ceiling 0.99) so DeeDee is clearly audible even at low phone volume without harsh clipping.
    """
    if len(wav_bytes) < 46 or not wav_bytes.startswith(b"RIFF") or wav_bytes[8:12] != b"WAVE":
        return wav_bytes
    # Locate the 'data' chunk safely (standard 44-byte header starts at offset 36)
    data_pos = wav_bytes.find(b"data", 12, min(len(wav_bytes), 128))
    if data_pos < 0 or data_pos + 8 >= len(wav_bytes):
        return wav_bytes
    pcm_start = data_pos + 8
    pcm_raw = wav_bytes[pcm_start:]
    if len(pcm_raw) < 4 or (len(pcm_raw) % 2) != 0:
        return wav_bytes

    samples = array("h")
    samples.frombytes(pcm_raw)
    if sys.byteorder != "little":
        samples.byteswap()

    # Stage 1: Lightweight 140 Hz high-pass + gentle vocal presence lift (2-4 kHz)
    floats: list[float] = [0.0] * len(samples)
    hp_y = 0.0
    hp_prev_x = 0.0
    em_prev = 0.0
    hp_alpha = 0.92  # ~140 Hz high-pass at 11025 Hz
    sq_sum = 0.0
    active_count = 0
    for idx, s in enumerate(samples):
        x = s / 32768.0
        hp_y = hp_alpha * (hp_y + x - hp_prev_x)
        hp_prev_x = x
        # Subtle vocal presence boost (0.28 pre-emphasis enhances consonant clarity on small speakers)
        shaped = hp_y - 0.28 * em_prev
        em_prev = hp_y
        floats[idx] = shaped
        if shaped > 0.0085 or shaped < -0.0085:
            sq_sum += shaped * shaped
            active_count += 1

    if active_count < 16:
        return wav_bytes

    active_rms = math.sqrt(sq_sum / active_count)
    if active_rms <= 1e-4:
        return wav_bytes

    gain = min(max_gain, max(1.0, target_rms / active_rms))

    # Stage 2: Broadcast gain + smooth tanh soft-knee limiter (linear to 0.86, ceiling at 0.99)
    knee = 0.86
    headroom = 0.13
    for idx, fval in enumerate(floats):
        x = fval * gain
        ax = abs(x)
        if ax > knee:
            y = knee + headroom * math.tanh((ax - knee) / headroom)
            x = y if x >= 0.0 else -y
        val = int(round(x * 32767.0))
        if val > 32767:
            val = 32767
        elif val < -32768:
            val = -32768
        samples[idx] = val

    if sys.byteorder != "little":
        samples.byteswap()
    return wav_bytes[:pcm_start] + samples.tobytes()


def synthesize_wav_bytes(
    text: str,
    timeout: float = 10.0,
    runner: Optional[Callable[[str, float], subprocess.CompletedProcess[str]]] = None,
) -> bytes:
    """Synthesize spoken `text` into normalized compact mono RIFF/WAVE audio bytes in memory."""
    clean = sanitize_speech_text(text)
    if not clean:
        raise TTSError("No speakable text provided.")

    if runner is None:
        with _TTS_CACHE_LOCK:
            cached = _TTS_CACHE.get(clean)
            if cached is not None:
                _TTS_CACHE.move_to_end(clean)
                return cached

    text_b64 = base64.b64encode(clean.encode("utf-8")).decode("ascii")

    b64_out = ""
    if runner is None:
        # Fast path: lazy persistent warm PowerShell SAPI worker (~15-85ms per turn!)
        try:
            b64_out = _DEFAULT_WARM_TTS.synthesize_b64(text_b64)
        except TTSError:
            b64_out = ""

    if not b64_out:
        active_runner = runner or _default_run_tts
        try:
            res = active_runner(text_b64, timeout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise TTSError(f"Windows TTS invocation failed: {exc}") from None

        if res.returncode != 0 or not (res.stdout or "").strip():
            err = (res.stderr or "").strip()[:160]
            raise TTSError(f"Windows TTS failed (rc={res.returncode}): {err}")
        b64_out = res.stdout.strip()

    try:
        wav = base64.b64decode(b64_out)
    except Exception as exc:
        raise TTSError(f"Invalid TTS audio output ({exc}).") from None

    if len(wav) < 44 or not wav.startswith(b"RIFF"):
        raise TTSError("Windows TTS returned malformed WAV data.")
    normalized = normalize_wav_loudness(wav)
    if runner is None:
        with _TTS_CACHE_LOCK:
            _TTS_CACHE[clean] = normalized
            _TTS_CACHE.move_to_end(clean)
            while len(_TTS_CACHE) > _TTS_CACHE_MAX_ENTRIES:
                _TTS_CACHE.popitem(last=False)
    return normalized
