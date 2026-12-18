"""Lightweight Cloudflare Quick Tunnel (`cloudflared`) supervisor for DeeDee Mini App.

Runs `cloudflared tunnel --url http://127.0.0.1:<port> --no-autoupdate` completely hidden
(`CREATE_NO_WINDOW`) at BelowNormal priority so the mobile DeeDee HUD gets a real valid
HTTPS certificate (required by mobile phone microphones and Telegram Mini Apps) with zero
Cloudflare account or firewall ports needed.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import threading
import time
from typing import Optional


_RESERVED_SUBDOMAINS = frozenset({"api", "www", "update", "updates", "tunnel", "cdn", "status"})
_TRYCLOUDFLARE_URL_RE = re.compile(r"https://([a-z0-9][a-z0-9-]*[a-z0-9])\.trycloudflare\.com\b", re.IGNORECASE)


def find_cloudflared_executable() -> Optional[Path]:
    """Locate `cloudflared.exe` via PATH or common Windows install locations."""
    from_path = shutil.which("cloudflared")
    if from_path:
        return Path(from_path)

    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "cloudflared" / "cloudflared.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "cloudflared.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "cloudflared" / "cloudflared.exe",
    ]
    for path in candidates:
        if path and path.is_file():
            return path
    return None


def extract_tunnel_url(line: str) -> Optional[str]:
    """Extract an assigned `https://<slug>.trycloudflare.com` URL (ignoring `api.trycloudflare.com`)."""
    for m in _TRYCLOUDFLARE_URL_RE.finditer(line or ""):
        sub = m.group(1).lower()
        if sub in _RESERVED_SUBDOMAINS or "-" not in sub:
            continue
        return f"https://{sub}.trycloudflare.com"
    return None


class CloudflareQuickTunnel:
    """Manages a single hidden `cloudflared` quick-tunnel subprocess cleanly."""

    def __init__(
        self,
        local_port: int,
        logger: logging.Logger,
        cloudflared_exe: Optional[Path] = None,
    ) -> None:
        self._local_port = int(local_port)
        self._logger = logger
        self._exe = cloudflared_exe or find_cloudflared_executable()
        self._proc: Optional[subprocess.Popen[str]] = None
        self._drain_thread: Optional[threading.Thread] = None
        self._url_ready = threading.Event()
        self._conn_ready = threading.Event()
        self._public_url: Optional[str] = None
        self._lock = threading.Lock()

    @property
    def public_url(self) -> Optional[str]:
        with self._lock:
            return self._public_url

    @property
    def is_running(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None

    def start(self, timeout_seconds: float = 26.0, max_attempts: int = 3) -> Optional[str]:
        """Start cloudflared with IPv4 + automatic protocol retry until an edge connection registers."""
        if self._exe is None or not self._exe.is_file():
            self._logger.info("cloudflared not found; DeeDee Mini App HTTPS tunnel disabled.")
            return None

        attempts = max(1, int(max_attempts))
        # Try QUIC twice first (since many networks block TCP 7844 / HTTP2), then HTTP2, then QUIC
        protocols = ("quic", "quic", "http2", "quic")
        for attempt in range(1, attempts + 1):
            proto = protocols[(attempt - 1) % len(protocols)]
            url = self._start_once(timeout_seconds=timeout_seconds, protocol=proto)
            if url:
                return url
            if attempt < attempts:
                self._logger.info(
                    "Retrying cloudflared HTTPS tunnel (%d/%d)...",
                    attempt + 1,
                    attempts,
                )
                time.sleep(1.5)
        return None

    def _start_once(self, timeout_seconds: float = 24.0, protocol: str = "quic") -> Optional[str]:
        """Spawn a single cloudflared attempt and wait for BOTH URL assignment and edge registration."""
        self.stop()
        self._url_ready.clear()
        self._conn_ready.clear()
        with self._lock:
            self._public_url = None
            self._last_error_line = ""

        cmd = [
            str(self._exe),
            "tunnel",
            "--url",
            f"http://127.0.0.1:{self._local_port}",
            "--protocol",
            protocol,
            "--edge-ip-version",
            "4",
            "--no-autoupdate",
        ]
        creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) | getattr(
            subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0x00004000
        )

        try:
            self._proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=creation_flags,
                stdin=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._logger.warning("Could not launch cloudflared tunnel: %s", exc)
            return None

        self._drain_thread = threading.Thread(
            target=self._drain_output,
            args=(self._proc,),
            daemon=True,
        )
        self._drain_thread.start()

        deadline = time.monotonic() + max(5.0, float(timeout_seconds))
        while time.monotonic() < deadline:
            if self._url_ready.is_set() and self._conn_ready.is_set():
                url = self.public_url
                if url:
                    self._logger.info("DeeDee HTTPS tunnel ready (%s): %s", protocol, url)
                    return url
            if self._proc.poll() is not None:
                break
            time.sleep(0.2)

        with self._lock:
            err_detail = getattr(self, "_last_error_line", "")
            got_url = bool(self._public_url)
        if err_detail:
            self._logger.warning("cloudflared quick tunnel (%s) failed: %s", protocol, err_detail)
        elif got_url:
            self._logger.warning("cloudflared (%s) assigned URL but edge connection never registered.", protocol)
        else:
            self._logger.warning("Timed out waiting for cloudflared (%s) HTTPS tunnel URL.", protocol)
        self.stop()
        return None

    def _drain_output(self, proc: subprocess.Popen[str]) -> None:
        """Continuously drain cloudflared output so pipe buffers never stall the tunnel."""
        stream = proc.stdout
        if stream is None:
            return
        try:
            for line in stream:
                stripped = line.strip()
                low = stripped.lower()
                if "failed to request" in low or "err " in low or "unable to establish" in low:
                    with self._lock:
                        self._last_error_line = stripped[:200]
                if not self._url_ready.is_set():
                    url = extract_tunnel_url(stripped)
                    if url:
                        with self._lock:
                            self._public_url = url
                        self._url_ready.set()
                if not self._conn_ready.is_set() and "registered tunnel connection" in low:
                    self._conn_ready.set()
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def stop(self) -> None:
        """Terminate cloudflared cleanly so no orphan tunnel processes remain."""
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        with self._lock:
            self._public_url = None
        self._url_ready.clear()
        self._conn_ready.clear()
