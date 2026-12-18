# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec file for KABOOM-Remote.exe."""

from pathlib import Path

ROOT = Path(SPECPATH).resolve().parent

COMMON_EXCLUDES = [
    "tkinter",
    "_tkinter",
    "unittest",
    "pytest",
    "pydoc",
    "doctest",
    "matplotlib",
    "numpy",
    "pandas",
    "scipy",
    "PIL",
    "cv2",
    "torch",
    "torchvision",
    "ultralytics",
    "PyQt5",
    "PyQt6",
    "PySide6",
    "wx",
    "playwright",
    "selenium",
    "django",
    "flask",
    "streamlit",
    "fastapi",
    "faster_whisper",
    "ctranslate2",
    "onnxruntime",
    "av",
    "huggingface_hub",
    "tokenizers",
]

a = Analysis(
    [str(ROOT / "src" / "kaboom" / "remote" / "main.py")],
    pathex=[str(ROOT / "src")],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=COMMON_EXCLUDES,
    noarchive=False,
    optimize=1,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="KABOOM-Remote",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "assets" / "kaboom.ico"),
    version=str(ROOT / "specs" / "version_remote.txt"),
)
