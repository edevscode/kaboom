"""Zero-dependency Windows Text-to-Speech (WAV) synthesizer for DeeDee's voice.

Synthesizes spoken replies into compact 16 kHz 16-bit mono WAV bytes directly in memory
using Windows built-in `System.Speech` (`Microsoft Zira Desktop` preferred, falling back
to the default installed voice). Guarantees audible voice playback on every mobile
browser and Telegram WebView where client-side `speechSynthesis` may be muted.
"""

from __future__ import annotations

from array import array
import base64
import math
import os
import re
import subprocess
import sys
from typing import Callable, Optional


MAX_TTS_CHARS = 360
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
    "$s.Rate = 1; "
    "$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono); "
    "$ms = New-Object System.IO.MemoryStream; "
    "$s.SetOutputToAudioStream($ms, $fmt); "
    "$s.Speak($t); "
    "$s.Dispose(); "
    "$raw = $ms.ToArray(); $ms.Dispose(); "
    # Write standard 44-byte RIFF/WAVE header around 16kHz 16-bit mono PCM
    "$bw = New-Object System.IO.MemoryStream; "
    "$w = New-Object System.IO.BinaryWriter($bw); "
    "$w.Write([System.Text.Encoding]::ASCII.GetBytes('RIFF')); "
    "$w.Write([int](36 + $raw.Length)); "
    "$w.Write([System.Text.Encoding]::ASCII.GetBytes('WAVEfmt ')); "
    "$w.Write([int]16); $w.Write([Int16]1); $w.Write([Int16]1); "
    "$w.Write([int]16000); $w.Write([int]32000); $w.Write([Int16]2); $w.Write([Int16]16); "
    "$w.Write([System.Text.Encoding]::ASCII.GetBytes('data')); "
    "$w.Write([int]$raw.Length); $w.Write($raw); $w.Flush(); "
    "[Console]::Out.Write([Convert]::ToBase64String($bw.ToArray())); "
    "$w.Dispose(); $bw.Dispose()"
)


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
    target_rms: float = 0.24,
    max_gain: float = 4.2,
) -> bytes:
    """Boost quiet Windows SAPI 16-bit PCM WAV audio cleanly using soft-knee limiting.

    Pure Python stdlib (`array('h')`): boosts active speech to ~-12 dBFS RMS with smooth
    soft-knee peak limiting above 0.85 so DeeDee sounds loud & clear on mobile speakers
    without harsh digital clipping. Returns input unchanged for non-standard WAV layouts.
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

    # Compute active-speech RMS (skip near-silence samples so pauses don't distort gain)
    sq_sum = 0.0
    active_count = 0
    for s in samples:
        if s > 280 or s < -280:
            v = s / 32768.0
            sq_sum += v * v
            active_count += 1
    if active_count < 16:
        return wav_bytes

    active_rms = math.sqrt(sq_sum / active_count)
    if active_rms <= 1e-4:
        return wav_bytes

    gain = min(max_gain, max(1.0, target_rms / active_rms))
    if gain <= 1.05:
        return wav_bytes

    # Linear up to 0.82, smooth tanh soft-knee ceiling at 0.97 (zero harsh clipping)
    knee = 0.82
    headroom = 0.15
    for idx, s in enumerate(samples):
        x = (s / 32768.0) * gain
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
    runner: Callable[[str, float], subprocess.CompletedProcess[str]] = _default_run_tts,
) -> bytes:
    """Synthesize spoken `text` into normalized 16kHz mono RIFF/WAVE audio bytes in memory."""
    clean = sanitize_speech_text(text)
    if not clean:
        raise TTSError("No speakable text provided.")
    text_b64 = base64.b64encode(clean.encode("utf-8")).decode("ascii")
    try:
        res = runner(text_b64, timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TTSError(f"Windows TTS invocation failed: {exc}") from None

    if res.returncode != 0 or not (res.stdout or "").strip():
        err = (res.stderr or "").strip()[:160]
        raise TTSError(f"Windows TTS failed (rc={res.returncode}): {err}")

    try:
        wav = base64.b64decode(res.stdout.strip())
    except Exception as exc:
        raise TTSError(f"Invalid TTS audio output ({exc}).") from None

    if len(wav) < 44 or not wav.startswith(b"RIFF"):
        raise TTSError("Windows TTS returned malformed WAV data.")
    return normalize_wav_loudness(wav)
