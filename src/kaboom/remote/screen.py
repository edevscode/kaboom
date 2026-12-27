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
import threading
from typing import Optional
import uuid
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
DEFAULT_LIVE_JPEG_WIDTH = 960
DEFAULT_LIVE_JPEG_QUALITY = 58
_DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = ctypes.c_void_p(-4)
_dpi_initialized = False


class ScreenCaptureError(Exception):
    """Raised when the screen cannot be captured (e.g., locked desktop or Session 0)."""


class ScreenLockedError(ScreenCaptureError):
    """Raised when Windows appears locked, asleep, or returning an all-black GDI frame."""


@dataclass(frozen=True)
class CapturedFrame:
    """In-memory encoded screenshot (PNG or JPEG) with dimensions."""

    png_bytes: bytes
    width: int
    height: int
    source_width: int
    source_height: int
    content_type: str = "image/png"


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
            content_type="image/png",
        )
    finally:
        if mem_dc and old_obj:
            _gdi32.SelectObject(mem_dc, old_obj)
        if hbitmap:
            _gdi32.DeleteObject(hbitmap)
        if mem_dc:
            _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(0, screen_dc)


# --- Zero-Dependency Windows GDI+ JPEG Encoder (~8x smaller Live Screen mobile data) ---

class _GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [
        ("GdiplusVersion", wintypes.UINT),
        ("DebugEventCallback", ctypes.c_void_p),
        ("SuppressBackgroundThread", wintypes.BOOL),
        ("SuppressExternalCodecs", wintypes.BOOL),
    ]


class _EncoderParameter(ctypes.Structure):
    _fields_ = [
        ("Guid", _GUID),
        ("NumberOfValues", wintypes.ULONG),
        ("Type", wintypes.ULONG),
        ("Value", ctypes.c_void_p),
    ]


class _EncoderParameters(ctypes.Structure):
    _fields_ = [
        ("Count", wintypes.UINT),
        ("Parameter", _EncoderParameter * 1),
    ]


def _make_guid(s: str) -> _GUID:
    return _GUID.from_buffer_copy(uuid.UUID(s).bytes_le)


_CLSID_JPEG_ENCODER = _make_guid("557cf401-1a04-11d3-9a73-0000f81ef32e")
_ENCODER_QUALITY_GUID = _make_guid("1d5be4b5-fa4a-452d-9cdd-5db35105e7eb")
_GDIPLUS_LOCK = threading.Lock()
_GDIPLUS_TOKEN: Optional[ctypes.c_size_t] = None
_GDIPLUS_DLL: Optional[ctypes.WinDLL] = None
_OLE32_DLL: Optional[ctypes.WinDLL] = None
_KERNEL32_DLL: Optional[ctypes.WinDLL] = None


def _ensure_gdiplus() -> bool:
    """Initialize Windows GDI+ once in-process for fast zero-dependency JPEG encoding."""
    global _GDIPLUS_TOKEN, _GDIPLUS_DLL, _OLE32_DLL, _KERNEL32_DLL
    with _GDIPLUS_LOCK:
        if _GDIPLUS_TOKEN is not None and _GDIPLUS_DLL is not None:
            return True
        try:
            gp = ctypes.WinDLL("gdiplus", use_last_error=True)
            ole = ctypes.WinDLL("ole32", use_last_error=True)
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)

            gp.GdiplusStartup.argtypes = [ctypes.POINTER(ctypes.c_size_t), ctypes.POINTER(_GdiplusStartupInput), ctypes.c_void_p]
            gp.GdiplusStartup.restype = ctypes.c_int
            gp.GdipCreateBitmapFromHBITMAP.argtypes = [wintypes.HBITMAP, wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]
            gp.GdipCreateBitmapFromHBITMAP.restype = ctypes.c_int
            gp.GdipSaveImageToStream.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID), ctypes.c_void_p]
            gp.GdipSaveImageToStream.restype = ctypes.c_int
            gp.GdipDisposeImage.argtypes = [ctypes.c_void_p]
            gp.GdipDisposeImage.restype = ctypes.c_int

            ole.CreateStreamOnHGlobal.argtypes = [wintypes.HGLOBAL, wintypes.BOOL, ctypes.POINTER(ctypes.c_void_p)]
            ole.CreateStreamOnHGlobal.restype = ctypes.c_long
            ole.GetHGlobalFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.HGLOBAL)]
            ole.GetHGlobalFromStream.restype = ctypes.c_long

            k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
            k32.GlobalLock.restype = ctypes.c_void_p
            k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            k32.GlobalUnlock.restype = wintypes.BOOL
            k32.GlobalSize.argtypes = [wintypes.HGLOBAL]
            k32.GlobalSize.restype = ctypes.c_size_t

            token = ctypes.c_size_t(0)
            si = _GdiplusStartupInput(1, None, False, False)
            if int(gp.GdiplusStartup(ctypes.byref(token), ctypes.byref(si), None)) != 0:
                return False
            _GDIPLUS_TOKEN = token
            _GDIPLUS_DLL = gp
            _OLE32_DLL = ole
            _KERNEL32_DLL = k32
            return True
        except Exception:
            return False


def _encode_hbitmap_to_jpeg(hbitmap: int, quality: int = DEFAULT_LIVE_JPEG_QUALITY) -> Optional[bytes]:
    """Encode a Win32 HBITMAP directly into compact in-memory JPEG bytes via GDI+."""
    if not hbitmap or not _ensure_gdiplus():
        return None
    assert _GDIPLUS_DLL is not None and _OLE32_DLL is not None and _KERNEL32_DLL is not None
    gp_img = ctypes.c_void_p()
    out_stream = ctypes.c_void_p()
    try:
        if int(_GDIPLUS_DLL.GdipCreateBitmapFromHBITMAP(hbitmap, None, ctypes.byref(gp_img))) != 0 or not gp_img.value:
            return None
        if int(_OLE32_DLL.CreateStreamOnHGlobal(None, True, ctypes.byref(out_stream))) < 0 or not out_stream.value:
            return None

        q_val = wintypes.ULONG(max(25, min(95, int(quality))))
        params = _EncoderParameters()
        params.Count = 1
        params.Parameter[0].Guid = _ENCODER_QUALITY_GUID
        params.Parameter[0].NumberOfValues = 1
        params.Parameter[0].Type = 4  # EncoderParameterValueTypeLong
        params.Parameter[0].Value = ctypes.addressof(q_val)

        if int(_GDIPLUS_DLL.GdipSaveImageToStream(gp_img, out_stream, ctypes.byref(_CLSID_JPEG_ENCODER), ctypes.byref(params))) != 0:
            return None

        h_out = wintypes.HGLOBAL()
        if int(_OLE32_DLL.GetHGlobalFromStream(out_stream, ctypes.byref(h_out))) < 0 or not h_out.value:
            return None
        size = int(_KERNEL32_DLL.GlobalSize(h_out))
        if size <= 16:
            return None
        ptr = _KERNEL32_DLL.GlobalLock(h_out)
        if not ptr:
            return None
        try:
            data = ctypes.string_at(ptr, size)
        finally:
            _KERNEL32_DLL.GlobalUnlock(h_out)
        return data if data.startswith(b"\xff\xd8\xff") else None
    except Exception:
        return None
    finally:
        if gp_img.value:
            try:
                _GDIPLUS_DLL.GdipDisposeImage(gp_img)
            except Exception:
                pass
        if out_stream.value:
            try:
                vtbl = ctypes.cast(out_stream, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
                ctypes.WINFUNCTYPE(wintypes.ULONG, ctypes.c_void_p)(vtbl[2])(out_stream)
            except Exception:
                pass


def capture_screen_jpeg(
    max_width: int = DEFAULT_LIVE_JPEG_WIDTH,
    quality: int = DEFAULT_LIVE_JPEG_QUALITY,
) -> CapturedFrame:
    """Capture desktop into compact mobile-friendly JPEG (~65-85 KB vs ~590 KB PNG), falling back to PNG."""
    _ensure_dpi_aware()
    screen_dc = _user32.GetDC(0)
    if not screen_dc:
        raise ScreenCaptureError("Could not acquire Windows screen DC.")

    mem_dc: Optional[int] = None
    hbitmap: Optional[int] = None
    old_obj: Optional[int] = None
    try:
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
            mem_dc, 0, 0, dst_w, dst_h, screen_dc, 0, 0, src_w, src_h, SRCCOPY | CAPTUREBLT
        )
        if not ok:
            raise ScreenLockedError("Screen capture blocked (Windows may be locked or on a secure desktop).")

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = dst_w
        bmi.bmiHeader.biHeight = -dst_h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB
        buf_size = dst_w * dst_h * 4
        pixel_buf = (ctypes.c_ubyte * buf_size)()
        lines = _gdi32.GetDIBits(
            mem_dc, hbitmap, 0, dst_h, ctypes.byref(pixel_buf), ctypes.byref(bmi), DIB_RGB_COLORS
        )
        if lines <= 0:
            raise ScreenCaptureError("GetDIBits failed to read desktop pixels.")
        raw_bgra = bytes(pixel_buf)
        if _is_frame_all_black(raw_bgra):
            raise ScreenLockedError("Screen appears locked or asleep (captured frame is blank).")

        # Deselect bitmap before handing HBITMAP to GDI+ (required by GDI/GDI+ interop)
        _gdi32.SelectObject(mem_dc, old_obj)
        old_obj = None

        jpg_bytes = _encode_hbitmap_to_jpeg(hbitmap, quality=quality)
        if jpg_bytes:
            return CapturedFrame(
                png_bytes=jpg_bytes,
                width=dst_w,
                height=dst_h,
                source_width=src_w,
                source_height=src_h,
                content_type="image/jpeg",
            )
        png_bytes = encode_bgra_to_png(raw_bgra, width=dst_w, height=dst_h, compression_level=6)
        return CapturedFrame(
            png_bytes=png_bytes,
            width=dst_w,
            height=dst_h,
            source_width=src_w,
            source_height=src_h,
            content_type="image/png",
        )
    finally:
        if mem_dc and old_obj:
            _gdi32.SelectObject(mem_dc, old_obj)
        if hbitmap:
            _gdi32.DeleteObject(hbitmap)
        if mem_dc:
            _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(0, screen_dc)


_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_DWMWA_EXTENDED_FRAME_BOUNDS = 9
_CF_DIB = 8
_GMEM_MOVEABLE = 0x0002
_SHELL_DESKTOP_CLASSES = frozenset(
    {"Progman", "WorkerW", "Shell_TrayWnd", "Shell_SecondaryTrayWnd"}
)


@dataclass(frozen=True)
class ActiveWindowCapture:
    """Native-resolution capture of the currently focused window (or full screen fallback)."""

    frame: CapturedFrame
    window_title: str = ""
    is_full_screen: bool = False
    clipboard_copied: bool = False


def copy_bgra_to_clipboard(bgra_bytes: bytes, width: int, height: int) -> bool:
    """Copy a top-down 32-bit BGRA image to the Windows Clipboard as standard bottom-up CF_DIB."""
    if width <= 0 or height <= 0:
        return False
    expected = width * height * 4
    if len(bgra_bytes) < expected:
        return False

    # Flip rows to bottom-up DIB so every Windows app pastes right-side-up cleanly
    row_bytes = width * 4
    flipped = bytearray(expected)
    src_mv = memoryview(bgra_bytes)[:expected]
    dst_mv = memoryview(flipped)
    for y in range(height):
        src_row = (height - 1 - y) * row_bytes
        dst_row = y * row_bytes
        dst_mv[dst_row : dst_row + row_bytes] = src_mv[src_row : src_row + row_bytes]

    hdr = BITMAPINFOHEADER()
    hdr.biSize = ctypes.sizeof(BITMAPINFOHEADER)
    hdr.biWidth = width
    hdr.biHeight = height  # Positive = standard bottom-up DIB for clipboard
    hdr.biPlanes = 1
    hdr.biBitCount = 32
    hdr.biCompression = BI_RGB
    hdr.biSizeImage = expected

    dib_payload = bytes(hdr) + bytes(flipped)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    _user32.OpenClipboard.argtypes = [wintypes.HWND]
    _user32.OpenClipboard.restype = wintypes.BOOL
    _user32.EmptyClipboard.argtypes = []
    _user32.EmptyClipboard.restype = wintypes.BOOL
    _user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    _user32.SetClipboardData.restype = wintypes.HANDLE
    _user32.CloseClipboard.argtypes = []
    _user32.CloseClipboard.restype = wintypes.BOOL

    opened = False
    for _ in range(5):
        if _user32.OpenClipboard(0):
            opened = True
            break
        threading.Event().wait(0.03)
    if not opened:
        return False

    hmem = 0
    try:
        _user32.EmptyClipboard()
        hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, len(dib_payload))
        if not hmem:
            return False
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, dib_payload, len(dib_payload))
        finally:
            kernel32.GlobalUnlock(hmem)
        if not _user32.SetClipboardData(_CF_DIB, hmem):
            return False
        # Clipboard now owns hmem; do NOT free it
        hmem = 0
        return True
    except Exception:
        return False
    finally:
        if hmem:
            kernel32.GlobalFree(hmem)
        _user32.CloseClipboard()


def _get_foreground_window_rect_and_title() -> tuple[Optional[tuple[int, int, int, int]], str]:
    """Return `(left, top, right, bottom), title` for the active user window, or `(None, '')`."""
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.IsWindowVisible.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = wintypes.BOOL
    _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.GetWindowRect.restype = wintypes.BOOL
    _user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetClassNameW.restype = ctypes.c_int
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = wintypes.c_int
    _user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    _user32.GetWindowTextW.restype = wintypes.c_int

    hwnd = int(_user32.GetForegroundWindow() or 0)
    if not hwnd or not _user32.IsWindowVisible(hwnd) or _user32.IsIconic(hwnd):
        return None, ""

    cls_buf = ctypes.create_unicode_buffer(256)
    cls_len = _user32.GetClassNameW(hwnd, cls_buf, 256)
    cls_name = cls_buf.value[:cls_len] if cls_len > 0 else ""
    if cls_name in _SHELL_DESKTOP_CLASSES:
        return None, ""

    title = ""
    tlen = _user32.GetWindowTextLengthW(hwnd)
    if tlen > 0:
        tbuf = ctypes.create_unicode_buffer(tlen + 1)
        _user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
        title = tbuf.value.strip()

    rect = wintypes.RECT()
    got_rect = False
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
        hr = dwmapi.DwmGetWindowAttribute(
            hwnd,
            _DWMWA_EXTENDED_FRAME_BOUNDS,
            ctypes.byref(rect),
            ctypes.sizeof(rect),
        )
        got_rect = hr == 0
    except Exception:
        got_rect = False

    if not got_rect:
        got_rect = bool(_user32.GetWindowRect(hwnd, ctypes.byref(rect)))

    if not got_rect or rect.right <= rect.left or rect.bottom <= rect.top:
        return None, title
    return (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)), title


def capture_active_window_png(
    copy_to_clipboard: bool = True,
    compression_level: int = 6,
) -> ActiveWindowCapture:
    """Capture the currently focused open window (clamped cleanly to screen) as sharp PNG.

    Falls back cleanly to full primary desktop when Desktop/Taskbar is focused.
    """
    _ensure_dpi_aware()
    screen_dc = _user32.GetDC(0)
    if not screen_dc:
        raise ScreenCaptureError("Could not acquire Windows screen DC.")

    mem_dc: Optional[int] = None
    hbitmap: Optional[int] = None
    old_obj: Optional[int] = None
    try:
        phys_w = int(_gdi32.GetDeviceCaps(screen_dc, DESKTOPHORZRES))
        phys_h = int(_gdi32.GetDeviceCaps(screen_dc, DESKTOPVERTRES))
        virt_x = int(_user32.GetSystemMetrics(_SM_XVIRTUALSCREEN))
        virt_y = int(_user32.GetSystemMetrics(_SM_YVIRTUALSCREEN))
        virt_w = max(phys_w, int(_user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)))
        virt_h = max(phys_h, int(_user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)))
        if virt_w <= 0 or virt_h <= 0:
            raise ScreenCaptureError("Desktop reported zero dimensions.")

        win_rect, win_title = _get_foreground_window_rect_and_title()
        is_full_screen = False
        if win_rect is not None:
            left = max(virt_x, win_rect[0])
            top = max(virt_y, win_rect[1])
            right = min(virt_x + virt_w, win_rect[2])
            bottom = min(virt_y + virt_h, win_rect[3])
            cap_w = right - left
            cap_h = bottom - top
            if cap_w < 64 or cap_h < 64:
                win_rect = None
        if win_rect is None:
            left, top = 0, 0
            cap_w = max(phys_w, int(_user32.GetSystemMetrics(SM_CXSCREEN)))
            cap_h = max(phys_h, int(_user32.GetSystemMetrics(SM_CYSCREEN)))
            is_full_screen = True

        mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
        if not mem_dc:
            raise ScreenCaptureError("CreateCompatibleDC failed.")
        hbitmap = _gdi32.CreateCompatibleBitmap(screen_dc, cap_w, cap_h)
        if not hbitmap:
            raise ScreenCaptureError("CreateCompatibleBitmap failed.")
        old_obj = _gdi32.SelectObject(mem_dc, hbitmap)
        if not old_obj:
            raise ScreenCaptureError("SelectObject failed.")

        ok = _gdi32.StretchBlt(
            mem_dc,
            0,
            0,
            cap_w,
            cap_h,
            screen_dc,
            left,
            top,
            cap_w,
            cap_h,
            SRCCOPY | CAPTUREBLT,
        )
        if not ok:
            raise ScreenLockedError("Screen capture blocked (Windows may be locked or on a secure desktop).")

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = cap_w
        bmi.bmiHeader.biHeight = -cap_h
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        buf_size = cap_w * cap_h * 4
        pixel_buf = (ctypes.c_ubyte * buf_size)()
        lines = _gdi32.GetDIBits(
            mem_dc,
            hbitmap,
            0,
            cap_h,
            ctypes.byref(pixel_buf),
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
        )
        if lines <= 0:
            raise ScreenCaptureError("GetDIBits failed to read window pixels.")

        raw_bgra = bytes(pixel_buf)
        if _is_frame_all_black(raw_bgra):
            raise ScreenLockedError("Screen appears locked or asleep (captured frame is blank).")

        copied = copy_bgra_to_clipboard(raw_bgra, cap_w, cap_h) if copy_to_clipboard else False
        png_bytes = encode_bgra_to_png(raw_bgra, width=cap_w, height=cap_h, compression_level=compression_level)
        return ActiveWindowCapture(
            frame=CapturedFrame(
                png_bytes=png_bytes,
                width=cap_w,
                height=cap_h,
                source_width=cap_w,
                source_height=cap_h,
                content_type="image/png",
            ),
            window_title=win_title,
            is_full_screen=is_full_screen,
            clipboard_copied=copied,
        )
    finally:
        if mem_dc and old_obj:
            _gdi32.SelectObject(mem_dc, old_obj)
        if hbitmap:
            _gdi32.DeleteObject(hbitmap)
        if mem_dc:
            _gdi32.DeleteDC(mem_dc)
        _user32.ReleaseDC(0, screen_dc)
