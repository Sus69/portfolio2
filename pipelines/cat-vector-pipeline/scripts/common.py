"""Shared utilities for the cat vector animation pipeline."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any, Iterable

import cv2
import numpy as np


PROJECT_ROOT = Path(__file__).resolve().parent.parent


def configure_logging(verbose: bool = False) -> logging.Logger:
    """Configure root logger for pipeline execution."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    return logging.getLogger("cat_pipeline")


def find_ffmpeg() -> str:
    """Locate an FFmpeg executable from PATH or imageio-ffmpeg."""
    system_ffmpeg = shutil.which("ffmpeg")
    if system_ffmpeg:
        return system_ffmpeg
    try:
        import imageio_ffmpeg

        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and Path(exe).exists():
            return exe
    except ImportError:
        pass
    raise FileNotFoundError(
        "FFmpeg executable not found on PATH and imageio-ffmpeg is unavailable."
    )


def find_ffprobe() -> str | None:
    """Locate ffprobe if available on PATH."""
    return shutil.which("ffprobe")


def find_svgo() -> list[str] | None:
    """Locate the SVGO CLI command (local node_modules or global PATH)."""
    candidates = [
        PROJECT_ROOT / "node_modules" / ".bin" / "svgo.cmd",
        PROJECT_ROOT / "node_modules" / ".bin" / "svgo",
    ]
    for candidate in candidates:
        if candidate.exists():
            return [str(candidate)]
    global_svgo = shutil.which("svgo")
    if global_svgo:
        return [global_svgo]
    npx = shutil.which("npx")
    if npx:
        return [npx, "--no-install", "svgo"]
    return None


def save_json(path: Path, data: Any) -> None:
    """Write JSON data cleanly with UTF-8 encoding."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)


def load_json(path: Path) -> Any:
    """Load JSON file with UTF-8 encoding."""
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def sorted_frame_files(directory: Path, suffix: str) -> list[Path]:
    """Return frame files sorted naturally by filename."""
    return sorted(
        (p for p in directory.iterdir() if p.is_file() and p.suffix.lower() == suffix.lower()),
        key=lambda p: p.name,
    )


def render_svg_to_rgba(svg_path: Path, width: int | None = None, height: int | None = None) -> np.ndarray:
    """Render an SVG file to an RGBA uint8 numpy array using PyQt6.QtSvg."""
    from PyQt6 import QtCore, QtGui, QtSvg

    app = QtGui.QGuiApplication.instance()
    if app is None:
        # Offscreen platform keeps headless rendering clean without stealing focus.
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QtGui.QGuiApplication([])

    svg_bytes = svg_path.read_bytes()
    renderer = QtSvg.QSvgRenderer(QtCore.QByteArray(svg_bytes))
    if not renderer.isValid():
        raise RuntimeError(f"Invalid SVG cannot be rendered: {svg_path}")

    default_size = renderer.defaultSize()
    target_w = width or max(1, default_size.width())
    target_h = height or max(1, default_size.height())

    image = QtGui.QImage(target_w, target_h, QtGui.QImage.Format.Format_RGBA8888)
    image.fill(QtCore.Qt.GlobalColor.transparent)
    painter = QtGui.QPainter(image)
    painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QtCore.QRectF(0, 0, target_w, target_h))
    painter.end()

    ptr = image.bits()
    ptr.setsize(target_w * target_h * 4)
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape((target_h, target_w, 4)).copy()
    return arr


def ensure_clean_dir(directory: Path) -> Path:
    """Create directory if needed and remove stale frame artifacts of the same stage."""
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def run_subprocess(cmd: Iterable[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    """Run an external tool subprocess and return CompletedProcess."""
    return subprocess.run(
        list(cmd),
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
