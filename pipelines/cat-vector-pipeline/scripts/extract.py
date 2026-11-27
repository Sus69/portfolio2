"""Stage 1: Video frame extraction and metadata manifest generation using FFmpeg."""

from __future__ import annotations

import argparse
import logging
import re
import subprocess
from pathlib import Path
from typing import Any

import cv2

from .common import find_ffmpeg, find_ffprobe, save_json

logger = logging.getLogger("cat_pipeline.extract")

_SHOWINFO_RE = re.compile(
    r"n:\s*(?P<n>\d+)\s+"
    r"pts:\s*(?P<pts>-?\d+)\s+"
    r"pts_time:(?P<pts_time>-?[\d.]+)\s+"
    r"(?:pos:\s*(?P<pos>-?\d+)\s+)?"
    r".*?"
    r"duration:\s*(?P<duration>-?\d+)\s+"
    r"duration_time:(?P<duration_time>-?[\d.]+)\s+"
    r".*?"
    r"iskey:(?P<iskey>\d+)\s+"
    r"type:(?P<frame_type>[IPB?])"
)
_TIMEBASE_RE = re.compile(r"config in time_base:\s*(\d+)/(\d+),\s*frame_rate:\s*(\d+)/(\d+)")
_STREAM_RES_RE = re.compile(
    r"Stream #0:\d+.*?Video:\s*(?P<codec>[a-zA-Z0-9_]+).*?,\s*(?P<pix_fmt>[a-zA-Z0-9_]+).*?,\s*(?P<w>\d+)x(?P<h>\d+)"
)
_FPS_RE = re.compile(r"(\d+(?:\.\d+)?)\s+fps")
_DURATION_RE = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")


def _probe_video_with_ffprobe(ffprobe_exe: str, video_path: Path) -> dict[str, Any]:
    """Query exact container and stream metadata via ffprobe when available."""
    cmd = [
        ffprobe_exe,
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        "-select_streams",
        "v:0",
        str(video_path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if res.returncode != 0:
        return {}
    import json

    try:
        data = json.loads(res.stdout)
    except json.JSONDecodeError:
        return {}
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}
    return {
        "codec": stream.get("codec_name"),
        "pix_fmt": stream.get("pix_fmt"),
        "width": stream.get("width"),
        "height": stream.get("height"),
        "r_frame_rate": stream.get("r_frame_rate"),
        "avg_frame_rate": stream.get("avg_frame_rate"),
        "time_base": stream.get("time_base"),
        "nb_frames": int(stream["nb_frames"]) if str(stream.get("nb_frames", "")).isdigit() else None,
        "duration_seconds": float(fmt["duration"]) if fmt.get("duration") else None,
        "bit_rate": int(fmt["bit_rate"]) if str(fmt.get("bit_rate", "")).isdigit() else None,
    }


def _parse_ratio(ratio_str: str | None) -> float | None:
    if not ratio_str or "/" not in ratio_str:
        return None
    num, den = ratio_str.split("/", 1)
    try:
        d = float(den)
        return float(num) / d if d != 0 else None
    except ValueError:
        return None


def _parse_ffmpeg_metadata(stderr_text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse stream metadata and per-frame showinfo records from FFmpeg stderr."""
    meta: dict[str, Any] = {}
    frames: list[dict[str, Any]] = []

    res_match = _STREAM_RES_RE.search(stderr_text)
    if res_match:
        meta["codec"] = res_match.group("codec")
        meta["pix_fmt"] = res_match.group("pix_fmt")
        meta["width"] = int(res_match.group("w"))
        meta["height"] = int(res_match.group("h"))

    fps_match = _FPS_RE.search(stderr_text)
    if fps_match:
        meta["stream_fps"] = float(fps_match.group(1))

    dur_match = _DURATION_RE.search(stderr_text)
    if dur_match:
        h, m, s = int(dur_match.group(1)), int(dur_match.group(2)), float(dur_match.group(3))
        meta["container_duration_seconds"] = round(h * 3600 + m * 60 + s, 6)

    tb_match = _TIMEBASE_RE.search(stderr_text)
    if tb_match:
        meta["time_base"] = f"{tb_match.group(1)}/{tb_match.group(2)}"
        num, den = int(tb_match.group(3)), int(tb_match.group(4))
        if den > 0:
            meta["frame_rate_rational"] = f"{num}/{den}"
            meta["stream_fps"] = num / den

    for line in stderr_text.splitlines():
        if "pts_time:" not in line:
            continue
        m = _SHOWINFO_RE.search(line)
        if m:
            frames.append(
                {
                    "source_index": int(m.group("n")),
                    "pts": int(m.group("pts")),
                    "pts_time": float(m.group("pts_time")),
                    "duration_pts": int(m.group("duration")),
                    "duration_time": float(m.group("duration_time")),
                    "is_keyframe": bool(int(m.group("iskey"))),
                    "frame_type": m.group("frame_type"),
                }
            )
    return meta, frames


def extract_frames(
    video_path: Path,
    output_dir: Path,
    fps: float | None = None,
    clean: bool = True,
) -> dict[str, Any]:
    """Extract sequential PNG frames from an MP4 video and write manifest.json.

    By default (fps=None), preserves original frame order, resolution, and timestamps
    using FFmpeg passthrough mode so no frames are arbitrarily dropped or duplicated.
    """
    if not video_path.exists():
        raise FileNotFoundError(f"Input video not found: {video_path}")

    png_dir = output_dir / "png"
    png_dir.mkdir(parents=True, exist_ok=True)
    if clean:
        for stale in png_dir.glob("frame_*.png"):
            stale.unlink()

    ffmpeg_exe = find_ffmpeg()
    ffprobe_exe = find_ffprobe()
    probe_meta = _probe_video_with_ffprobe(ffprobe_exe, video_path) if ffprobe_exe else {}

    filter_chain = f"fps={fps},showinfo" if fps is not None and fps > 0 else "showinfo"
    fps_mode = "cfr" if (fps is not None and fps > 0) else "passthrough"
    out_pattern = str(png_dir / "frame_%04d.png")

    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-i",
        str(video_path),
        "-fps_mode",
        fps_mode,
        "-vf",
        filter_chain,
        "-start_number",
        "1",
        out_pattern,
    ]
    logger.info("Extracting frames from %s (fps_mode=%s, filter=%s)", video_path.name, fps_mode, filter_chain)
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if proc.returncode != 0:
        raise RuntimeError(f"FFmpeg frame extraction failed (exit {proc.returncode}):\n{proc.stderr}")

    parsed_meta, showinfo_frames = _parse_ffmpeg_metadata(proc.stderr)
    extracted_files = sorted(png_dir.glob("frame_*.png"), key=lambda p: p.name)
    if not extracted_files:
        raise RuntimeError(f"FFmpeg produced zero PNG frames in {png_dir}")

    # Verify exact frame dimensions on the first frame.
    sample = cv2.imread(str(extracted_files[0]), cv2.IMREAD_UNCHANGED)
    if sample is None:
        raise RuntimeError(f"Unable to read extracted frame: {extracted_files[0]}")
    height, width = sample.shape[:2]

    # Compute source timing and VFR status from actual PTS timestamps.
    pts_times = [f["pts_time"] for f in showinfo_frames]
    deltas = [
        round(pts_times[i + 1] - pts_times[i], 6)
        for i in range(len(pts_times) - 1)
        if pts_times[i + 1] >= pts_times[i]
    ]
    is_vfr = False
    if len(deltas) >= 2:
        min_d, max_d = min(deltas), max(deltas)
        is_vfr = (max_d - min_d) > 0.002

    avg_delta = (sum(deltas) / len(deltas)) if deltas else None
    source_fps = (
        _parse_ratio(probe_meta.get("avg_frame_rate"))
        or parsed_meta.get("stream_fps")
        or (1.0 / avg_delta if avg_delta and avg_delta > 0 else None)
    )
    effective_fps = float(fps) if (fps is not None and fps > 0) else (
        1.0 / avg_delta if avg_delta and avg_delta > 0 else source_fps
    )

    if len(pts_times) >= 2:
        last_dur = showinfo_frames[-1]["duration_time"]
        if last_dur <= 0 and avg_delta:
            last_dur = avg_delta
        actual_duration = round((pts_times[-1] - pts_times[0]) + last_dur, 6)
    else:
        actual_duration = probe_meta.get("duration_seconds") or parsed_meta.get("container_duration_seconds")

    frame_entries: list[dict[str, Any]] = []
    for idx, png_path in enumerate(extracted_files, start=1):
        info = showinfo_frames[idx - 1] if (idx - 1) < len(showinfo_frames) else {}
        pts_t = info.get("pts_time")
        if idx < len(extracted_files) and idx < len(showinfo_frames):
            next_t = showinfo_frames[idx].get("pts_time")
            frame_dur = round(next_t - pts_t, 6) if (pts_t is not None and next_t is not None) else None
        else:
            frame_dur = info.get("duration_time") if info.get("duration_time", 0) > 0 else (
                round(avg_delta, 6) if avg_delta else None
            )

        frame_entries.append(
            {
                "frame_number": idx,
                "filename": png_path.name,
                "relative_path": f"png/{png_path.name}",
                "pts": info.get("pts"),
                "pts_time": pts_t,
                "duration_seconds": frame_dur,
                "is_keyframe": info.get("is_keyframe"),
                "frame_type": info.get("frame_type"),
            }
        )

    manifest: dict[str, Any] = {
        "source_video": str(video_path.resolve()),
        "source_filename": video_path.name,
        "output_directory": str(output_dir.resolve()),
        "width": width,
        "height": height,
        "extracted_frame_count": len(extracted_files),
        "source_fps": round(source_fps, 6) if source_fps else None,
        "effective_fps": round(effective_fps, 6) if effective_fps else None,
        "requested_fps": fps,
        "fps_mode": fps_mode,
        "variable_frame_rate": is_vfr,
        "duration_seconds": actual_duration,
        "container_duration_seconds": probe_meta.get("duration_seconds") or parsed_meta.get("container_duration_seconds"),
        "time_base": probe_meta.get("time_base") or parsed_meta.get("time_base"),
        "codec": probe_meta.get("codec") or parsed_meta.get("codec"),
        "pix_fmt": probe_meta.get("pix_fmt") or parsed_meta.get("pix_fmt"),
        "frames": frame_entries,
    }

    manifest_path = output_dir / "manifest.json"
    save_json(manifest_path, manifest)
    logger.info(
        "Extracted %d frames (%dx%d, %.3f fps, duration=%.3fs, vfr=%s) -> %s",
        len(extracted_files),
        width,
        height,
        effective_fps or 0.0,
        actual_duration or 0.0,
        is_vfr,
        manifest_path,
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Extract video frames to PNG with metadata manifest.")
    parser.add_argument("video", type=Path, help="Path to input MP4 video")
    parser.add_argument("--output", type=Path, required=True, help="Output directory for extracted frames")
    parser.add_argument("--fps", type=float, default=None, help="Optional target FPS (default: preserve source timing)")
    args = parser.parse_args()
    extract_frames(args.video, args.output, fps=args.fps)


if __name__ == "__main__":
    main()
