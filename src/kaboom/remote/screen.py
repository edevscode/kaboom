"""Pure-stdlib, zero-dependency, in-memory Win32 screen capture for KABOOM - Remote.

Captures the primary desktop cleanly using Win32 GDI (`StretchBlt` with `HALFTONE`
downscaling to phone-friendly HD width) and encodes directly to PNG in memory via stdlib
`zlib` + `struct`. Never writes screenshot files to disk and strictly releases all GDI
handles in `finally:` blocks to avoid leaks across live-monitoring frames.
"""

from __future__ import annotations

import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import struct
from typing import Optional
import zlib


SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
HALFTONE = 4
DIB_RGB_COLORS = 0
BI_RGB = 0

SM_CXSCREEN = 0
SM_CYSCREEN = 1
DESKTOPHORZRES = 118
DESKTOPVERTRES = 117

DEFAULT_MAX_WIDTH = 1280
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_dpi_initialized = False


class ScreenCaptureError(Exception):
    """Raised when the screen cannot be captured (e.g., locked desktop or Session 0)."""


class ScreenLockedError(ScreenCaptureError):
    """Raised when Windows appears locked, asleep, or returning an all-black GDI frame."""


@dataclass(frozen=True)
class CapturedFrame:
    """In-memory encoded PNG screenshot with dimensions."""

    png_bytes: bytes
    width: int
    height: int
    source_width: int
    source_height: int


class BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


class BITMAPINFO(ctypes.Structure):
    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", wintypes.DWORD * 3),
    ]


_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)

_user32.GetDC.argtypes = [wintypes.HWND]
_user32.GetDC.restype = wintypes.HDC

_user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
_user32.ReleaseDC.restype = ctypes.c_int

_user32.GetSystemMetrics.argtypes = [ctypes.c_int]
_user32.GetSystemMetrics.restype = ctypes.c_int

_gdi32.GetDeviceCaps.argtypes = [wintypes.HDC, ctypes.c_int]
_gdi32.GetDeviceCaps.restype = ctypes.c_int

_gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
_gdi32.CreateCompatibleDC.restype = wintypes.HDC

_gdi32.DeleteDC.argtypes = [wintypes.HDC]
_gdi32.DeleteDC.restype = wintypes.BOOL

_gdi32.CreateCompatibleBitmap.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
_gdi32.CreateCompatibleBitmap.restype = wintypes.HBITMAP

_gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
_gdi32.SelectObject.restype = wintypes.HGDIOBJ

_gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
_gdi32.DeleteObject.restype = wintypes.BOOL

_gdi32.SetStretchBltMode.argtypes = [wintypes.HDC, ctypes.c_int]
_gdi32.SetStretchBltMode.restype = ctypes.c_int

_gdi32.SetBrushOrgEx.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
_gdi32.SetBrushOrgEx.restype = wintypes.BOOL

_gdi32.StretchBlt.argtypes = [
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.HDC, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
    wintypes.DWORD,
]
_gdi32.StretchBlt.restype = wintypes.BOOL

_gdi32.GetDIBits.argtypes = [
    wintypes.HDC,
    wintypes.HBITMAP,
    wintypes.UINT,
    wintypes.UINT,
    ctypes.c_void_p,
    ctypes.POINTER(BITMAPINFO),
    wintypes.UINT,
]
_gdi32.GetDIBits.restype = ctypes.c_int


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(data, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def encode_bgra_to_png(
    bgra_bytes: bytes,
    width: int,
    height: int,
    compression_level: int = 1,
) -> bytes:
    """Encode top-down 32-bit BGRA raw pixels into a standard 24-bit RGB PNG in memory."""
    if width <= 0 or height <= 0:
        raise ValueError("Invalid image dimensions.")
    expected = width * height * 4
    if len(bgra_bytes) < expected:
        raise ValueError(f"BGRA buffer too small ({len(bgra_bytes)} < {expected}).")

    # Fast C-speed channel shuffle via slice assignment into a preallocated bytearray
    rgb = bytearray(width * height * 3)
    mv = memoryview(bgra_bytes)[:expected]
    rgb[0::3] = mv[2::4]  # R
    rgb[1::3] = mv[1::4]  # G
    rgb[2::3] = mv[0::4]  # B

    row_stride = width * 3
    raw_scanlines = bytearray((row_stride + 1) * height)
    rgb_mv = memoryview(rgb)
    out_mv = memoryview(raw_scanlines)
    # Filter type 0 (None) at start of each scanline (bytearray is already zero-initialized)
    for y in range(height):
        dst_start = y * (row_stride + 1) + 1
        src_start = y * row_stride
        out_mv[dst_start : dst_start + row_stride] = rgb_mv[src_start : src_start + row_stride]

    compressed = zlib.compress(raw_scanlines, level=max(0, min(9, int(compression_level))))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit truecolor RGB

    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", compressed)
        + _png_chunk(b"IEND", b"")
    )


def _is_frame_all_black(bgra_bytes: bytes) -> bool:
    """Fast sampled check detecting Windows Lock Screen / UAC secure desktop black frames."""
    n = len(bgra_bytes)
    if n < 16:
        return True
    # Sample ~400 pixels evenly across the image; ignore alpha byte (every 4th byte)
    step = max(4, (n // 400) & ~3)
    for i in range(0, n - 3, step):
        if bgra_bytes[i] or bgra_bytes[i + 1] or bgra_bytes[i + 2]:
            return False
    return True


def compute_scaled_dimensions(src_w: int, src_h: int, max_width: int = DEFAULT_MAX_WIDTH) -> tuple[int, int]:
    """Scale (src_w, src_h) proportionally so width <= max_width (never upscales)."""
    if src_w <= 0 or src_h <= 0:
        raise ValueError("Source dimensions must be positive.")
    if max_width <= 0 or src_w <= max_width:
        return src_w, src_h
    scale = max_width / float(src_w)
    dst_w = max(1, int(round(src_w * scale)))
    dst_h = max(1, int(round(src_h * scale)))
    return dst_w, dst_h


def _ensure_dpi_aware() -> None:
    """Enable Per-Monitor V2 DPI awareness once so scaled laptops capture full 100% screen."""
    global _dpi_initialized
    if _dpi_initialized:
        return
    _dpi_initialized = True
    try:
        fn = getattr(_user32, "SetProcessDpiAwarenessContext", None)
        if fn is not None:
            fn.argtypes = [ctypes.c_void_p]
            fn.restype = wintypes.BOOL
            if fn(_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2):
                return
    except Exception:
        pass
    try:
        fn2 = getattr(_user32, "SetProcessDPIAware", None)
        if fn2 is not None:
            fn2.argtypes = []
            fn2.restype = wintypes.BOOL
            fn2()
    except Exception:
        pass


def capture_screen_png(
    max_width: int = DEFAULT_MAX_WIDTH,
    compression_level: int = 1,
) -> CapturedFrame:
    """Capture the primary Windows desktop directly into an in-memory PNG `CapturedFrame`."""
    _ensure_dpi_aware()
    screen_dc = _user32.GetDC(0)
    if not screen_dc:
        raise ScreenCaptureError("Could not acquire Windows screen DC.")

    mem_dc: Optional[int] = None
    hbitmap: Optional[int] = None
    old_obj: Optional[int] = None
    try:
        # DESKTOPHORZRES / DESKTOPVERTRES return true physical pixels even under Windows DPI scaling
        phys_w = int(_gdi32.GetDeviceCaps(screen_dc, DESKTOPHORZRES))
        phys_h = int(_gdi32.GetDeviceCaps(screen_dc, DESKTOPVERTRES))
        log_w = int(_user32.GetSystemMetrics(SM_CXSCREEN))
        log_h = int(_user32.GetSystemMetrics(SM_CYSCREEN))
        src_w = max(phys_w, log_w)
        src_h = max(phys_h, log_h)
        if src_w <= 0 or src_h <= 0:
            raise ScreenCaptureError("Desktop reported zero dimensions.")

        dst_w, dst_h = compute_scaled_dimensions(src_w, src_h, max_width=max_width)

        mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            raise ScreenCaptureError("CreateCompatibleDC failed.")

        hbitmap = _gdi32.CreateCompatibleBitmap(screen_dc, dst_w, dst_h)
        if not hbitmap:
            raise ScreenCaptureError("CreateCompatibleBitmap failed.")

        old_obj = _gdi32.SelectObject(mem_dc, hbitmap)
        if not old_obj:
            raise ScreenCaptureError("SelectObject failed.")

        _gdi32.SetStretchBltMode(mem_dc, HALFTONE)
        _gdi32.SetBrushOrgEx(mem_dc, 0, 0, None)

        ok = _gdi32.StretchBlt(
            mem_dc,
            0,
            0,
            dst_w,
            dst_h,
            screen_dc,
            0,
            0,
            src_w,
            src_h,
            SRCCOPY | CAPTUREBLT,
        )
        if not ok:
            raise ScreenLockedError("Screen capture blocked (Windows may be locked or on a secure desktop).")

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = dst_w
        bmi.bmiHeader.biHeight = -dst_h  # Negative = top-down DIB so rows match PNG order
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf_size = dst_w * dst_h * 4
        pixel_buf = (ctypes.c_ubyte * buf_size)()
        lines = _gdi32.GetDIBits(
            mem_dc,
            hbitmap,
            0,
            dst_h,
            ctypes.byref(pixel_buf),
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
        )
        if lines <= 0:
            raise ScreenCaptureError("GetDIBits failed to read desktop pixels.")

        raw_bgra = bytes(pixel_buf)
        if _is_frame_all_black(raw_bgra):
            raise ScreenLockedError("Screen appears locked or asleep (captured frame is blank).")

        png_bytes = encode_bgra_to_png(
            raw_bgra,
            width=dst_w,
            height=dst_h,
            compression_level=compression_level,
        )
        return CapturedFrame(
            png_bytes=png_bytes,
            width=dst_w,
            height=dst_h,
            source_width=src_w,
            source_height=src_h,
        )
    finally:
        if mem_dc and old_obj:
            _gdi32.SelectObject(mem_dc, old_obj)
        if hbitmap:
            _gdi32.DeleteObject(hbitmap)
        if mem_dc:
            _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(0, screen_dc)
