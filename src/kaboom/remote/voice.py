"""Pluggable Speech-to-Text (STT) module for KABOOM - Remote voice commands.

Supports two zero-bloat transcription engines behind a clean `VoiceTranscriber` protocol:
1. `LocalWhisperTranscriber` (DEFAULT when `faster-whisper` is installed locally):
   100% local, zero API keys, zero accounts, zero cloud uploads. Runs a lazy on-demand
   low-priority background Python worker (`base` int8 via PyAV in-memory decoding) that
   auto-unloads after 90 seconds of idle so PC RAM returns to ~10 MB.
2. `GroqWhisperTranscriber` (optional cloud upgrade):
   Pure Python stdlib HTTPS multipart upload (`whisper-large-v3-turbo`).
"""

from __future__ import annotations

import base64
import http.client
import importlib.util
import json
import os
from pathlib import Path
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
from typing import Any, Callable, Optional, Protocol
from urllib.parse import urlparse

from kaboom.remote.config import DEFAULT_VOICE_MODEL, redact_token
from kaboom.shared.paths import get_app_data_dir
from kaboom.wakeup.restorer import _build_clean_child_env


GROQ_API_BASE = "https://api.groq.com/openai/v1"
MAX_VOICE_BYTES = 5 * 1024 * 1024  # 5 MB safety cap
MAX_VOICE_DURATION_SECONDS = 120   # 2 min safety cap


class VoiceTranscriptionError(Exception):
    """Raised when voice audio cannot be transcribed (API keys always redacted)."""

    def __init__(self, message: str, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class VoiceTranscriber(Protocol):
    """Protocol for pluggable voice-to-text backends."""

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.ogg",
        mime_type: str = "audio/ogg",
        prompt_hint: str = "",
    ) -> str:
        """Return transcribed text from raw audio bytes."""
        ...


_MIME_TO_EXT: dict[str, str] = {
    "audio/ogg": ".ogg",
    "audio/opus": ".ogg",
    "audio/webm": ".webm",
    "video/webm": ".webm",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/m4a": ".m4a",
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
}


def filename_for_mime_type(mime_type: str, fallback: str = "voice.ogg") -> str:
    """Return a Groq Whisper-compatible filename matching a browser/Telegram MIME type."""
    base_mime = (mime_type or "").split(";", 1)[0].strip().lower()
    ext = _MIME_TO_EXT.get(base_mime)
    if ext:
        return f"voice{ext}"
    return normalize_audio_filename(fallback)


def normalize_audio_filename(filename: str) -> str:
    """Normalize Telegram `.oga` filenames to `.ogg` for OpenAI/Groq Whisper compatibility."""
    clean = (filename or "voice.ogg").strip().replace("\\", "/").rsplit("/", 1)[-1]
    if not clean:
        return "voice.ogg"
    low = clean.lower()
    if low.endswith(".oga"):
        return clean[:-4] + ".ogg"
    if "." not in clean:
        return clean + ".ogg"
    return clean


def build_multipart_form_data(
    fields: dict[str, str],
    file_field_name: str,
    filename: str,
    file_bytes: bytes,
    content_type: str = "audio/ogg",
    boundary: Optional[str] = None,
) -> tuple[bytes, str]:
    """Encode an RFC-7578 `multipart/form-data` payload using pure stdlib."""
    bnd = boundary or f"----KaboomVoice{secrets.token_hex(12)}"
    safe_filename = normalize_audio_filename(filename).replace('"', "").replace("\r", "").replace("\n", "")
    safe_mime = (content_type or "audio/ogg").replace("\r", "").replace("\n", "")

    chunks: list[bytes] = []
    for key, val in fields.items():
        chunks.append(f"--{bnd}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8"))
        chunks.append(f"{val}\r\n".encode("utf-8"))

    chunks.append(f"--{bnd}\r\n".encode("ascii"))
    chunks.append(
        (
            f'Content-Disposition: form-data; name="{file_field_name}"; '
            f'filename="{safe_filename}"\r\n'
            f"Content-Type: {safe_mime}\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(file_bytes)
    chunks.append(f"\r\n--{bnd}--\r\n".encode("ascii"))

    return b"".join(chunks), f"multipart/form-data; boundary={bnd}"


class GroqWhisperTranscriber:
    """Zero-dependency Groq Whisper HTTPS client (`whisper-large-v3-turbo`)."""

    def __init__(
        self,
        api_key: str,
        model: str = DEFAULT_VOICE_MODEL,
        api_base: str = GROQ_API_BASE,
        ssl_context: Optional[ssl.SSLContext] = None,
        timeout: float = 20.0,
        connection_factory: Optional[Callable[[str, int, float, ssl.SSLContext], http.client.HTTPConnection]] = None,
    ) -> None:
        self._api_key = api_key.strip()
        self._model = (model or DEFAULT_VOICE_MODEL).strip()
        parsed = urlparse(api_base.rstrip("/"))
        self._scheme = (parsed.scheme or "https").lower()
        self._host = parsed.hostname or "api.groq.com"
        self._port = parsed.port or (443 if self._scheme == "https" else 80)
        self._base_path = parsed.path.rstrip("/")
        self._ssl_ctx = ssl_context or ssl.create_default_context()
        self._timeout = max(5.0, float(timeout))
        self._factory = connection_factory

    def _open_connection(self) -> http.client.HTTPConnection:
        if self._factory is not None:
            return self._factory(self._host, self._port, self._timeout, self._ssl_ctx)
        if self._scheme == "http":
            return http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        return http.client.HTTPSConnection(
            self._host,
            self._port,
            timeout=self._timeout,
            context=self._ssl_ctx,
        )

    def _scrub(self, message: str) -> str:
        return redact_token(message, extra_secrets=(self._api_key,))

    def verify_api_key(self) -> tuple[bool, str]:
        """Verify that the Groq API key authenticates cleanly via GET /models."""
        if not self._api_key:
            return False, "Missing Groq API key."
        path = f"{self._base_path}/models"
        conn: Optional[http.client.HTTPConnection] = None
        try:
            conn = self._open_connection()
            conn.request(
                "GET",
                path,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "User-Agent": "KABOOM-Remote/1.4",
                },
            )
            resp = conn.getresponse()
            raw = resp.read().decode("utf-8", errors="replace")
            if resp.status == 200:
                return True, f"Connected to Groq API (model: {self._model})."
            detail = resp.reason
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), dict):
                    detail = str(parsed["error"].get("message") or detail)
            except Exception:
                pass
            return False, self._scrub(f"Groq API HTTP {resp.status}: {detail}")
        except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
            return False, self._scrub(f"Groq network error: {exc}")
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.ogg",
        mime_type: str = "audio/ogg",
        prompt_hint: str = "",
    ) -> str:
        """Transcribe audio bytes via Groq Whisper API with fast retry on transient drops."""
        if not self._api_key:
            raise VoiceTranscriptionError("Groq API key is not configured.")
        if not audio_bytes:
            raise VoiceTranscriptionError("Voice message is empty.")
        if len(audio_bytes) > MAX_VOICE_BYTES:
            raise VoiceTranscriptionError("Voice message exceeds maximum supported size (5 MB).")

        fields: dict[str, str] = {
            "model": self._model,
            "response_format": "json",
            "temperature": "0",
        }
        if prompt_hint:
            # Guides Whisper on custom wake name ("DeeDee") and KABOOM terms in English/Taglish
            fields["prompt"] = prompt_hint[:240]

        body, content_type = build_multipart_form_data(
            fields=fields,
            file_field_name="file",
            filename=filename,
            file_bytes=audio_bytes,
            content_type=mime_type or "audio/ogg",
        )
        path = f"{self._base_path}/audio/transcriptions"
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": content_type,
            "Content-Length": str(len(body)),
            "User-Agent": "KABOOM-Remote/1.4",
        }

        last_err: Optional[Exception] = None
        for attempt in range(2):
            conn: Optional[http.client.HTTPConnection] = None
            try:
                conn = self._open_connection()
                conn.request("POST", path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", errors="replace")
                status = int(resp.status)
                reason = str(resp.reason or "")

                if status >= 500 and attempt == 0:
                    time.sleep(0.5)
                    continue

                if status >= 400:
                    detail = reason
                    try:
                        parsed_err = json.loads(raw)
                        if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), dict):
                            detail = str(parsed_err["error"].get("message") or detail)
                    except Exception:
                        pass
                    raise VoiceTranscriptionError(
                        self._scrub(f"Groq transcription HTTP {status}: {detail}"),
                        status_code=status,
                    )

                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise VoiceTranscriptionError(f"Groq returned invalid JSON ({exc}).") from None

                text = parsed.get("text") if isinstance(parsed, dict) else None
                if not isinstance(text, str):
                    raise VoiceTranscriptionError("Groq transcription response missing 'text'.")
                return text.strip()
            except VoiceTranscriptionError:
                raise
            except (http.client.HTTPException, OSError, TimeoutError, ssl.SSLError) as exc:
                last_err = exc
                if attempt == 0:
                    time.sleep(0.5)
            finally:
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass

        raise VoiceTranscriptionError(self._scrub(f"Groq transcription network error: {last_err}"))


# --- Zero-API-Key Local Faster-Whisper Worker (Lazy On-Demand + Idle Auto-Unload) ---

DEFAULT_LOCAL_WHISPER_MODEL = "base"
DEFAULT_LOCAL_WHISPER_IDLE_SECONDS = 300.0

_LOCAL_WHISPER_WORKER_SCRIPT = r"""
import base64
import ctypes
from ctypes import wintypes
import io
import json
import os
import sys
import time
import wave

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")


def _disable_windows_ecoqos() -> None:
    # Explicitly clear inherited Windows 11 EcoQoS throttling & boost to NORMAL priority
    # so on-demand Whisper never stalls for 20-35s when spawned from an Efficiency-Mode parent.
    if os.name != "nt":
        return
    try:
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.SetPriorityClass.restype = wintypes.BOOL
        proc = k32.GetCurrentProcess()
        k32.SetPriorityClass(proc, 0x00000020)  # NORMAL_PRIORITY_CLASS
        if hasattr(k32, "SetProcessInformation"):
            class _PPT(ctypes.Structure):
                _fields_ = [
                    ("Version", wintypes.DWORD),
                    ("ControlMask", wintypes.DWORD),
                    ("StateMask", wintypes.DWORD),
                ]
            k32.SetProcessInformation.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            k32.SetProcessInformation.restype = wintypes.BOOL
            state = _PPT(1, 1, 0)  # Disable PROCESS_POWER_THROTTLING_EXECUTION_SPEED
            k32.SetProcessInformation(proc, 4, ctypes.byref(state), ctypes.sizeof(state))
    except Exception:
        pass


_disable_windows_ecoqos()

import av
import numpy as np
from faster_whisper import WhisperModel

try:
    from scipy.signal import butter as _butter, sosfiltfilt as _sosfiltfilt
    _HAS_SCIPY_SIGNAL = True
except Exception:
    _HAS_SCIPY_SIGNAL = False


def _bandpass_speech(x: np.ndarray, sr: int = 16000, low_hz: float = 80.0, high_hz: float = 7600.0) -> np.ndarray:
    if _HAS_SCIPY_SIGNAL and x.size >= 32:
        nyq = sr * 0.5
        sos = _butter(4, [low_hz / nyq, min(high_hz / nyq, 0.98)], btype="bandpass", output="sos")
        return _sosfiltfilt(sos, x).astype(np.float32)
    # Pure-NumPy smooth rFFT cosine-tapered bandpass fallback
    spec = np.fft.rfft(x)
    freqs = np.fft.rfftfreq(x.size, d=1.0 / sr)
    mask = np.ones_like(freqs, dtype=np.float32)
    mask[freqs < (low_hz * 0.7)] = 0.0
    lo_ramp = (freqs >= (low_hz * 0.7)) & (freqs < low_hz)
    if np.any(lo_ramp):
        mask[lo_ramp] = 0.5 - 0.5 * np.cos(np.pi * (freqs[lo_ramp] - low_hz * 0.7) / (low_hz * 0.3))
    hi_cut = min(high_hz * 1.04, sr * 0.495)
    mask[freqs > hi_cut] = 0.0
    hi_ramp = (freqs > high_hz) & (freqs <= hi_cut)
    if np.any(hi_ramp) and hi_cut > high_hz:
        mask[hi_ramp] = 0.5 + 0.5 * np.cos(np.pi * (freqs[hi_ramp] - high_hz) / (hi_cut - high_hz))
    return np.fft.irfft(spec * mask, n=x.size).astype(np.float32)


def _isolate_voice_signal(audio: np.ndarray, sr: int = 16000) -> tuple[np.ndarray, dict]:
    # Isolate near-field human speech cleanly:
    # 1) 80-7600Hz bandpass (preserves crisp S/T/K/X/F consonants while cutting rumble)
    # 2) Pre-normalization near-field proximity gate (rejects distant TV/YouTube/room chatter in ~10ms
    #    BEFORE Whisper ever runs, and NEVER amplifies faint room audio 6x into Whisper!)
    # 3) SNR-adaptive spectral gating (bypasses gating on clean near voice >= 16dB) + gentle RMS normalization.
    t0 = time.perf_counter()
    audio_sec = float(audio.size) / float(sr) if sr > 0 else 0.0
    if audio.size < 400:
        return audio, {"dsp_ms": 0.0, "audio_sec": round(audio_sec, 2), "snr_db": 0.0, "rms": 0.0, "skipped_noise": True}

    x = audio.astype(np.float32) - float(np.mean(audio))
    x = _bandpass_speech(x, sr=sr, low_hz=80.0, high_hz=7600.0)

    n_fft = 512
    hop = 160
    snr_db = 0.0
    pre_active_rms = float(np.sqrt(np.mean(x * x)) + 1e-8)
    active_rms = pre_active_rms

    if x.size >= n_fft:
        win = np.hanning(n_fft).astype(np.float32)
        pad_len = (hop - (x.size - n_fft) % hop) % hop
        xp = np.pad(x, (0, pad_len))
        n_frames = 1 + (xp.size - n_fft) // hop
        raw_frames = np.lib.stride_tricks.sliding_window_view(xp, n_fft)[::hop]
        pre_frame_sq = np.mean(raw_frames * raw_frames, axis=1)
        pre_active_rms = float(np.sqrt(np.percentile(pre_frame_sq, 90)) + 1e-8)

        frames = raw_frames * win
        spec = np.fft.rfft(frames, axis=1)
        mag = np.abs(spec)
        frame_energy = np.mean(mag * mag, axis=1)

        q_count = max(1, int(n_frames * 0.25))
        quiet_idx = np.argpartition(frame_energy, q_count - 1)[:q_count]
        noise_mag = np.percentile(mag[quiet_idx], 75, axis=0, keepdims=True)
        noise_e = float(np.mean(frame_energy[quiet_idx]) + 1e-10)
        speech_e = float(np.percentile(frame_energy, 90) + 1e-10)
        snr_db = float(10.0 * np.log10(max(speech_e, 1e-10) / noise_e))

        # Near-field proximity gate BEFORE spectral subtraction or Whisper:
        # - Very quiet far-field audio (pre_active_rms < 0.015) is always dropped.
        # - Medium-quiet audio (pre_active_rms < 0.038) MUST stand sharply above ambient noise (snr >= 15.8 dB).
        # - Loud close-to-mic speech (pre_active_rms >= 0.038) passes even in short continuous-speech clips!
        if pre_active_rms < 0.015 or (pre_active_rms < 0.038 and snr_db < 15.8):
            dsp_ms = (time.perf_counter() - t0) * 1000.0
            return x, {
                "dsp_ms": round(dsp_ms, 1),
                "audio_sec": round(audio_sec, 2),
                "snr_db": round(snr_db, 1),
                "rms": round(pre_active_rms, 4),
                "skipped_noise": True,
            }

        # Only apply spectral subtraction when background noise is actually significant!
        # Clean near-field voice (snr >= 16 dB) bypasses spectral subtraction completely for crisp consonants.
        if snr_db < 16.0:
            if snr_db < 10.0 and audio_sec >= 1.5:
                oversub, floor = 1.15, 0.16
            else:
                oversub, floor = 0.65, 0.25
            gain = np.maximum(floor, 1.0 - oversub * (noise_mag / (mag + 1e-7)))
            if n_frames >= 3:
                g_smooth = gain.copy()
                g_smooth[1:-1] = 0.2 * gain[:-2] + 0.6 * gain[1:-1] + 0.2 * gain[2:]
                gain = g_smooth

            out_frames = np.fft.irfft(spec * gain, n=n_fft, axis=1) * win
            y = np.zeros(xp.size, dtype=np.float32)
            wsum = np.zeros(xp.size, dtype=np.float32)
            win2 = win * win
            for i in range(n_frames):
                s = i * hop
                y[s:s + n_fft] += out_frames[i]
                wsum[s:s + n_fft] += win2
            valid = wsum > 1e-6
            y[valid] /= wsum[valid]
            x = y[:x.size]

        # Recompute active RMS on isolated signal and trim leading/trailing dead silence
        frame_sq = np.mean(np.lib.stride_tricks.sliding_window_view(np.pad(x, (0, pad_len)), n_fft)[::hop] ** 2, axis=1)
        active_rms = float(np.sqrt(np.percentile(frame_sq, 85)) + 1e-8)
        frame_rms = np.sqrt(frame_sq)
        noise_floor_rms = float(np.percentile(frame_rms, 25))
        speech_gate = max(0.008, noise_floor_rms * 2.2, active_rms * 0.22)
        active_idx = np.flatnonzero(frame_rms >= speech_gate)
        if active_idx.size > 0:
            pad_samples = int(sr * 0.22)
            start_s = max(0, int(active_idx[0]) * hop - pad_samples)
            end_s = min(x.size, int(active_idx[-1]) * hop + n_fft + pad_samples)
            if (end_s - start_s) >= 400 and (end_s - start_s) < int(x.size * 0.92):
                x = x[start_s:end_s]

    if pre_active_rms < 0.015 or active_rms < 0.008:
        dsp_ms = (time.perf_counter() - t0) * 1000.0
        return x, {
            "dsp_ms": round(dsp_ms, 1),
            "audio_sec": round(audio_sec, 2),
            "snr_db": round(snr_db, 1),
            "rms": round(pre_active_rms, 4),
            "skipped_noise": True,
        }

    # Gentle peak-safe RMS normalization (capped at 2.8x so distant background sound is NEVER over-amplified!)
    rms = float(np.sqrt(np.mean(x * x)) + 1e-8)
    if rms > 0.005:
        gain_scale = min(2.8, 0.09 / rms)
        x = x * gain_scale
        peak = float(np.max(np.abs(x)) + 1e-8)
        if peak > 0.92:
            x = x * (0.92 / peak)

    dsp_ms = (time.perf_counter() - t0) * 1000.0
    return x.astype(np.float32), {
        "dsp_ms": round(dsp_ms, 1),
        "audio_sec": round(audio_sec, 2),
        "snr_db": round(snr_db, 1),
        "rms": round(pre_active_rms, 4),
        "skipped_noise": False,
    }


def _decode_audio_16k_mono(raw: bytes) -> np.ndarray:
    resampler = av.AudioResampler(format="s16", layout="mono", rate=16000)
    chunks = []
    try:
        with av.open(io.BytesIO(raw), mode="r") as container:
            stream = next((s for s in container.streams if s.type == "audio"), None)
            if stream is None:
                return np.zeros(0, dtype=np.float32)
            for frame in container.decode(stream):
                for resampled in resampler.resample(frame):
                    chunks.append(resampled.to_ndarray().reshape(-1))
            for resampled in resampler.resample(None):
                chunks.append(resampled.to_ndarray().reshape(-1))
    except Exception:
        # Pure stdlib WAV fallback if container header is simple PCM WAV
        with wave.open(io.BytesIO(raw), "rb") as wf:
            ch = wf.getnchannels()
            sw = wf.getsampwidth()
            frames = wf.readframes(wf.getnframes())
            if sw == 2 and frames:
                arr = np.frombuffer(frames, dtype=np.int16)
                if ch > 1:
                    arr = arr.reshape(-1, ch).mean(axis=1).astype(np.int16)
                return arr.astype(np.float32) / 32768.0
        raise
    if not chunks:
        return np.zeros(0, dtype=np.float32)
    return np.concatenate(chunks).astype(np.float32) / 32768.0


def main() -> int:
    model_name = os.environ.get("KABOOM_WHISPER_MODEL", "base")
    model_dir = os.environ.get("KABOOM_WHISPER_MODEL_DIR", "")
    if model_dir:
        os.makedirs(model_dir, exist_ok=True)
    # Match physical core count to avoid hyperthreading contention on low-core laptops
    cpu_threads = max(1, min(4, (os.cpu_count() or 2) // 2 or 2))
    kwargs = {"device": "cpu", "compute_type": "int8", "cpu_threads": cpu_threads}
    if model_dir:
        kwargs["download_root"] = model_dir
    try:
        model = WhisperModel(model_name, local_files_only=True, **kwargs)
    except Exception:
        model = WhisperModel(model_name, local_files_only=False, **kwargs)

    sys.stdout.write(json.dumps({"ready": True, "cpu_threads": cpu_threads}) + "\n")
    sys.stdout.flush()

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            if req.get("cmd") == "quit":
                break
            raw = base64.b64decode(req["audio_b64"])
            prompt = str(req.get("prompt") or "")[:500]
            audio_arr = _decode_audio_16k_mono(raw)
            iso_arr, metrics = _isolate_voice_signal(audio_arr, sr=16000)
            whisper_ms = 0.0
            if metrics.get("skipped_noise") or iso_arr.size < 400:
                text = ""
            else:
                tw = time.perf_counter()
                segs, _ = model.transcribe(
                    iso_arr,
                    language="en",
                    beam_size=2,
                    temperature=(0.0, 0.2),
                    repetition_penalty=1.2,
                    no_repeat_ngram_size=3,
                    without_timestamps=True,
                    condition_on_previous_text=False,
                    no_speech_threshold=0.6,
                    compression_ratio_threshold=2.2,
                    log_prob_threshold=-1.0,
                    vad_filter=True,
                    vad_parameters={
                        "threshold": 0.42,
                        "min_speech_duration_ms": 160,
                        "min_silence_duration_ms": 300,
                        "speech_pad_ms": 220,
                    },
                    initial_prompt=prompt or None,
                )
                text = " ".join(s.text.strip() for s in segs).strip()
                # Drop degenerate Whisper repetition loops (e.g. "open Google, open Google, ...")
                tokens = [t.strip(".,!?;:\"'").lower() for t in text.split() if t.strip(".,!?;:\"'")]
                if len(tokens) >= 8:
                    unique_ratio = len(set(tokens)) / float(len(tokens))
                    if unique_ratio < 0.28:
                        text = ""
                whisper_ms = (time.perf_counter() - tw) * 1000.0
            metrics["whisper_ms"] = round(whisper_ms, 1)
            sys.stdout.write(json.dumps({"ok": True, "text": text, "metrics": metrics}, ensure_ascii=False) + "\n")
        except Exception as exc:
            sys.stdout.write(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
"""


def get_default_whisper_model_dir() -> Path:
    """Return local cache directory for faster-whisper models (%LOCALAPPDATA%\\KABOOM\\models)."""
    return get_app_data_dir() / "models"


def find_host_python_executable() -> Optional[str]:
    """Locate a real host `python.exe` usable even when running inside frozen KABOOM-Remote.exe."""
    if not getattr(sys, "frozen", False):
        exe = Path(sys.executable)
        if exe.name.lower() == "pythonw.exe":
            sibling = exe.with_name("python.exe")
            if sibling.is_file():
                return str(sibling)
        if exe.is_file():
            return str(exe)

    candidates: list[Path] = []
    which_py = shutil.which("python")
    if which_py:
        p = Path(which_py)
        # Deprioritize Microsoft Store alias stub if a real Python exists
        if "windowsapps" not in str(p).lower():
            candidates.append(p)

    local_py_root = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Python"
    for root in (local_py_root, Path("C:\\"), Path(os.environ.get("ProgramFiles", r"C:\Program Files"))):
        if not root.is_dir():
            continue
        try:
            for child in sorted(root.glob("Python*"), reverse=True):
                cand = child / "python.exe"
                if cand.is_file():
                    candidates.append(cand)
        except OSError:
            continue

    if which_py and Path(which_py) not in candidates:
        candidates.append(Path(which_py))

    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return None


_LOCAL_WHISPER_CACHE_LOCK = threading.Lock()
_LOCAL_WHISPER_AVAILABLE_CACHE: Optional[bool] = None
_LOCAL_WHISPER_PYTHON_CACHE: Optional[str] = None


def is_local_whisper_available(force_refresh: bool = False) -> bool:
    """Return True if local `faster_whisper` + `av` + `numpy` are available on this PC."""
    global _LOCAL_WHISPER_AVAILABLE_CACHE, _LOCAL_WHISPER_PYTHON_CACHE
    with _LOCAL_WHISPER_CACHE_LOCK:
        if not force_refresh and _LOCAL_WHISPER_AVAILABLE_CACHE is not None:
            return _LOCAL_WHISPER_AVAILABLE_CACHE

        py_exe = find_host_python_executable()
        if not py_exe:
            _LOCAL_WHISPER_AVAILABLE_CACHE = False
            _LOCAL_WHISPER_PYTHON_CACHE = None
            return False

        # Fast in-process check when running unfrozen in the same interpreter
        if not getattr(sys, "frozen", False):
            ok = all(
                importlib.util.find_spec(mod) is not None
                for mod in ("faster_whisper", "av", "numpy")
            )
            _LOCAL_WHISPER_AVAILABLE_CACHE = ok
            _LOCAL_WHISPER_PYTHON_CACHE = py_exe if ok else None
            return ok

        # Frozen KABOOM-Remote.exe: probe host python.exe once with clean env (no _PYI_*)
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        try:
            res = subprocess.run(
                [
                    py_exe,
                    "-c",
                    "import importlib.util, sys; "
                    "sys.exit(0 if all(importlib.util.find_spec(m) for m in ('faster_whisper','av','numpy')) else 1)",
                ],
                capture_output=True,
                timeout=8.0,
                check=False,
                env=_build_clean_child_env(),
                creationflags=creation_flags,
            )
            ok = res.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False

        _LOCAL_WHISPER_AVAILABLE_CACHE = ok
        _LOCAL_WHISPER_PYTHON_CACHE = py_exe if ok else None
        return ok


class LocalWhisperTranscriber:
    """100% local, zero-API-key speech-to-text backed by lazy on-demand `faster-whisper`.

    Spawns a hidden low-priority host `python.exe` worker only when the first audio clip
    arrives, keeps the model warm across back-and-forth conversation turns (~1–2s/turn),
    and automatically terminates the worker after `idle_timeout_seconds` (default 90s) so
    background RAM returns to ~10 MB.
    """

    engine_label = "Local Whisper"

    def __init__(
        self,
        model_name: str = DEFAULT_LOCAL_WHISPER_MODEL,
        model_dir: Optional[Path] = None,
        idle_timeout_seconds: float = DEFAULT_LOCAL_WHISPER_IDLE_SECONDS,
        python_exe: Optional[str] = None,
        startup_timeout: float = 45.0,
        popen_factory: Optional[Callable[..., Any]] = None,
    ) -> None:
        self._model_name = (model_name or DEFAULT_LOCAL_WHISPER_MODEL).strip()
        self._model_dir = Path(model_dir) if model_dir is not None else get_default_whisper_model_dir()
        self._idle_timeout = max(5.0, float(idle_timeout_seconds))
        self._python_exe = python_exe
        self._startup_timeout = max(5.0, float(startup_timeout))
        self._popen_factory = popen_factory or subprocess.Popen

        self._lock = threading.Lock()
        self._proc: Optional[Any] = None
        self._idle_timer: Optional[threading.Timer] = None
        self._last_metrics: dict[str, Any] = {}

    @property
    def last_metrics(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._last_metrics)

    def _cancel_idle_timer_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def _arm_idle_timer_locked(self) -> None:
        self._cancel_idle_timer_locked()
        timer = threading.Timer(self._idle_timeout, self._on_idle_timeout)
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _on_idle_timeout(self) -> None:
        self.close()

    def _terminate_proc_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if getattr(proc, "stdin", None) is not None:
                try:
                    proc.stdin.write('{"cmd":"quit"}\n')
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
                proc.wait(timeout=2.5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
        for stream_name in ("stdout", "stderr"):
            stream = getattr(proc, stream_name, None)
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass

    def _ensure_worker_locked(self) -> Any:
        if self._proc is not None and self._proc.poll() is None:
            return self._proc

        self._terminate_proc_locked()
        py_exe = self._python_exe or find_host_python_executable()
        if not py_exe:
            raise VoiceTranscriptionError("Local Python interpreter not found for local Whisper.")

        env = _build_clean_child_env()
        env["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        env["KABOOM_WHISPER_MODEL"] = self._model_name
        env["KABOOM_WHISPER_MODEL_DIR"] = str(self._model_dir)

        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "NORMAL_PRIORITY_CLASS", 0x00000020
        )

        try:
            proc = self._popen_factory(
                [py_exe, "-u", "-c", _LOCAL_WHISPER_WORKER_SCRIPT],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                env=env,
                creationflags=creation_flags,
            )
        except OSError as exc:
            raise VoiceTranscriptionError(f"Could not start local Whisper worker: {exc}") from None

        ready_line = ""
        try:
            ready_line = proc.stdout.readline() if proc.stdout is not None else ""
        except OSError as exc:
            self._proc = proc
            self._terminate_proc_locked()
            raise VoiceTranscriptionError(f"Local Whisper worker failed during startup: {exc}") from None

        try:
            ready_obj = json.loads(ready_line) if ready_line else {}
        except json.JSONDecodeError:
            ready_obj = {}

        if not isinstance(ready_obj, dict) or not ready_obj.get("ready"):
            self._proc = proc
            self._terminate_proc_locked()
            raise VoiceTranscriptionError("Local Whisper worker did not initialize cleanly.")

        self._proc = proc
        return proc

    def transcribe(
        self,
        audio_bytes: bytes,
        filename: str = "voice.webm",
        mime_type: str = "audio/webm",
        prompt_hint: str = "",
    ) -> str:
        """Transcribe audio bytes locally using faster-whisper with automatic idle unload."""
        if not audio_bytes:
            raise VoiceTranscriptionError("Voice message is empty.")
        if len(audio_bytes) > MAX_VOICE_BYTES:
            raise VoiceTranscriptionError("Voice message exceeds maximum supported size (5 MB).")

        payload = json.dumps(
            {
                "audio_b64": base64.b64encode(audio_bytes).decode("ascii"),
                "filename": filename,
                "prompt": (prompt_hint or "")[:240],
            },
            ensure_ascii=False,
        )

        with self._lock:
            self._cancel_idle_timer_locked()
            try:
                proc = self._ensure_worker_locked()
                assert proc.stdin is not None and proc.stdout is not None
                proc.stdin.write(payload + "\n")
                proc.stdin.flush()
                raw_resp = proc.stdout.readline()
            except VoiceTranscriptionError:
                raise
            except (OSError, BrokenPipeError, ValueError) as exc:
                self._terminate_proc_locked()
                raise VoiceTranscriptionError(f"Local Whisper worker error: {exc}") from None

            if not raw_resp:
                self._terminate_proc_locked()
                raise VoiceTranscriptionError("Local Whisper worker exited unexpectedly.")

            try:
                resp = json.loads(raw_resp)
            except json.JSONDecodeError as exc:
                self._terminate_proc_locked()
                raise VoiceTranscriptionError(f"Invalid response from local Whisper worker ({exc}).") from None

            self._arm_idle_timer_locked()

            if not isinstance(resp, dict) or not resp.get("ok"):
                err = str(resp.get("error") or "Local transcription failed") if isinstance(resp, dict) else "Local transcription failed"
                raise VoiceTranscriptionError(f"Local Whisper error: {err}")

            raw_metrics = resp.get("metrics")
            self._last_metrics = raw_metrics if isinstance(raw_metrics, dict) else {}
            return str(resp.get("text") or "").strip()

    @property
    def is_worker_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def warmup(self) -> bool:
        """Pre-start the local Whisper worker in background so the first voice turn has 0ms cold start."""
        with self._lock:
            try:
                self._cancel_idle_timer_locked()
                self._ensure_worker_locked()
                self._arm_idle_timer_locked()
                return True
            except VoiceTranscriptionError:
                return False

    def close(self) -> None:
        """Immediately stop the local Whisper worker and cancel any pending idle timer."""
        with self._lock:
            self._cancel_idle_timer_locked()
            self._terminate_proc_locked()
