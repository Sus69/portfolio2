"""Preview GIF and visual inspection contact sheet generation from original, segmented, and SVG frames."""

from __future__ import annotations

import argparse
import logging
import subprocess
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from .common import find_ffmpeg, load_json, render_svg_to_rgba, sorted_frame_files

logger = logging.getLogger("cat_pipeline.preview")


def _make_checkerboard(width: int, height: int, tile: int = 12) -> np.ndarray:
    """Create an RGB dark-neutral checkerboard canvas to verify background transparency."""
    yy, xx = np.indices((height, width))
    even = ((yy // tile) + (xx // tile)) % 2 == 0
    board = np.empty((height, width, 3), dtype=np.uint8)
    board[even] = (72, 76, 84)
    board[~even] = (92, 97, 107)
    return board


def _composite_rgba_on_checkerboard(rgba: np.ndarray, tile: int = 12) -> np.ndarray:
    """Alpha-composite an RGBA uint8 image onto a checkerboard RGB array."""
    h, w = rgba.shape[:2]
    board = _make_checkerboard(w, h, tile=tile).astype(np.float32)
    alpha = rgba[:, :, 3:4].astype(np.float32) / 255.0
    rgb = rgba[:, :, :3].astype(np.float32)
    out = board * (1.0 - alpha) + rgb * alpha
    return np.clip(out, 0, 255).astype(np.uint8)


def _sample_indices(total: int, max_tiles: int = 24) -> list[int]:
    """Select evenly spaced frame indices including first and last frames."""
    if total <= max_tiles:
        return list(range(total))
    indices = np.linspace(0, total - 1, num=max_tiles, dtype=int).tolist()
    # Deduplicate while preserving order
    seen: set[int] = set()
    unique: list[int] = []
    for idx in indices:
        if idx not in seen:
            seen.add(idx)
            unique.append(idx)
    return unique


def _build_contact_sheet(
    images_rgb: list[tuple[str, np.ndarray]],
    output_path: Path,
    title: str,
    cols: int = 6,
    tile_w: int = 320,
    tile_h: int = 180,
) -> Path:
    """Assemble labeled RGB thumbnails into a high-clarity contact sheet PNG."""
    if not images_rgb:
        raise ValueError(f"Cannot build contact sheet '{title}' with zero images")

    rows = (len(images_rgb) + cols - 1) // cols
    header_h = 36
    label_h = 22
    pad = 4

    canvas_w = cols * (tile_w + pad) + pad
    canvas_h = header_h + rows * (tile_h + label_h + pad) + pad
    canvas = Image.new("RGB", (canvas_w, canvas_h), (24, 26, 31))
    draw = ImageDraw.Draw(canvas)
    font = ImageFont.load_default()

    draw.text((12, 10), title, fill=(235, 238, 244), font=font)

    for pos, (label, rgb_arr) in enumerate(images_rgb):
        r, c = divmod(pos, cols)
        x0 = pad + c * (tile_w + pad)
        y0 = header_h + pad + r * (tile_h + label_h + pad)

        draw.rectangle([x0, y0, x0 + tile_w - 1, y0 + label_h - 1], fill=(38, 41, 48))
        draw.text((x0 + 6, y0 + 5), label, fill=(220, 224, 232), font=font)

        pil_tile = Image.fromarray(rgb_arr).resize((tile_w, tile_h), Image.Resampling.LANCZOS)
        canvas.paste(pil_tile, (x0, y0 + label_h))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(output_path, format="PNG")
    return output_path


def generate_svg_preview_gif(
    svg_files: list[Path],
    output_gif: Path,
    fps: float = 24.0,
    max_width: int = 640,
) -> Path:
    """Render SVG frames directly and encode an animated preview GIF via FFmpeg."""
    if not svg_files:
        raise FileNotFoundError("No SVG files found for preview GIF generation")

    first_rgba = render_svg_to_rgba(svg_files[0])
    src_h, src_w = first_rgba.shape[:2]
    scale = min(1.0, float(max_width) / float(src_w))
    gif_w = max(2, int(round(src_w * scale)) // 2 * 2)
    gif_h = max(2, int(round(src_h * scale)) // 2 * 2)

    ffmpeg_exe = find_ffmpeg()
    filter_graph = (
        "split[s0][s1];"
        "[s0]palettegen=max_colors=64:stats_mode=diff[p];"
        "[s1][p]paletteuse=dither=none"
    )
    cmd = [
        ffmpeg_exe,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{gif_w}x{gif_h}",
        "-r",
        f"{fps:.6f}",
        "-i",
        "-",
        "-vf",
        filter_graph,
        "-loop",
        "0",
        str(output_gif),
    ]

    logger.info("Encoding SVG preview GIF (%dx%d @ %.2f fps, %d frames)...", gif_w, gif_h, fps, len(svg_files))
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None

    try:
        for svg_path in svg_files:
            rgba = render_svg_to_rgba(svg_path, width=gif_w, height=gif_h)
            comp_rgb = _composite_rgba_on_checkerboard(rgba, tile=10)
            proc.stdin.write(comp_rgb.tobytes())
        proc.stdin.close()
    except BrokenPipeError:
        pass

    stderr_bytes = proc.stderr.read() if proc.stderr else b""
    ret = proc.wait()
    if ret != 0:
        raise RuntimeError(f"FFmpeg GIF generation failed (exit {ret}): {stderr_bytes.decode('utf-8', 'replace')}")
    return output_gif


def generate_previews_and_sheets(
    output_dir: Path,
    max_sheet_tiles: int = 24,
    gif_width: int = 640,
) -> dict[str, Any]:
    """Generate animated preview.gif from SVG frames plus original, segmented, and SVG contact sheets."""
    manifest_path = output_dir / "manifest.json"
    manifest = load_json(manifest_path) if manifest_path.exists() else {}
    fps = float(manifest.get("effective_fps") or manifest.get("source_fps") or 24.0)

    png_files = sorted_frame_files(output_dir / "png", ".png")
    trans_files = sorted_frame_files(output_dir / "transparent", ".png")
    svg_files = sorted_frame_files(output_dir / "svg", ".svg")

    if not svg_files:
        raise FileNotFoundError(f"No SVG files found in {output_dir / 'svg'}")

    preview_gif = generate_svg_preview_gif(svg_files, output_dir / "preview.gif", fps=fps, max_width=gif_width)

    total = len(svg_files)
    sample_idxs = _sample_indices(total, max_tiles=max_sheet_tiles)

    tile_w, tile_h = 320, 180
    if png_files:
        sample_img = cv2.imread(str(png_files[0]), cv2.IMREAD_UNCHANGED)
        if sample_img is not None:
            sh, sw = sample_img.shape[:2]
            tile_h = max(60, int(round(tile_w * (sh / float(sw)))))

    orig_tiles: list[tuple[str, np.ndarray]] = []
    seg_tiles: list[tuple[str, np.ndarray]] = []
    svg_tiles: list[tuple[str, np.ndarray]] = []

    for idx in sample_idxs:
        if idx < len(png_files):
            bgr = cv2.imread(str(png_files[idx]), cv2.IMREAD_COLOR)
            if bgr is not None:
                orig_tiles.append((png_files[idx].stem, cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)))

        if idx < len(trans_files):
            bgra = cv2.imread(str(trans_files[idx]), cv2.IMREAD_UNCHANGED)
            if bgra is not None and bgra.shape[2] == 4:
                rgba = cv2.cvtColor(bgra, cv2.COLOR_BGRA2RGBA)
                small_rgba = cv2.resize(rgba, (tile_w, tile_h), interpolation=cv2.INTER_AREA)
                seg_tiles.append((trans_files[idx].stem, _composite_rgba_on_checkerboard(small_rgba, tile=10)))

        svg_path = svg_files[idx]
        svg_rgba = render_svg_to_rgba(svg_path, width=tile_w, height=tile_h)
        svg_tiles.append((svg_path.stem, _composite_rgba_on_checkerboard(svg_rgba, tile=10)))

    generated: dict[str, Any] = {
        "preview_gif": str(preview_gif),
        "gif_fps": fps,
        "sampled_frame_count": len(sample_idxs),
        "contact_sheets": {},
    }

    if orig_tiles:
        p = _build_contact_sheet(
            orig_tiles,
            output_dir / "contact_sheet_original.png",
            f"Original Video Frames ({len(orig_tiles)} of {len(png_files)})",
            tile_w=tile_w,
            tile_h=tile_h,
        )
        generated["contact_sheets"]["original"] = str(p)

    if seg_tiles:
        p = _build_contact_sheet(
            seg_tiles,
            output_dir / "contact_sheet_segmented.png",
            f"Segmented RGBA Frames ({len(seg_tiles)} of {len(trans_files)})",
            tile_w=tile_w,
            tile_h=tile_h,
        )
        generated["contact_sheets"]["segmented"] = str(p)

    if svg_tiles:
        p = _build_contact_sheet(
            svg_tiles,
            output_dir / "contact_sheet_svg.png",
            f"Final Optimised SVG Renders ({len(svg_tiles)} of {len(svg_files)})",
            tile_w=tile_w,
            tile_h=tile_h,
        )
        generated["contact_sheets"]["svg"] = str(p)

    logger.info("Generated preview GIF and %d contact sheets in %s", len(generated["contact_sheets"]), output_dir)
    return generated


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate preview GIF and contact sheets from pipeline output.")
    parser.add_argument("output_dir", type=Path, help="Output directory containing png/, transparent/, svg/")
    parser.add_argument("--tiles", type=int, default=24, help="Maximum tiles per contact sheet")
    parser.add_argument("--gif-width", type=int, default=640, help="Target width for preview.gif")
    args = parser.parse_args()
    generate_previews_and_sheets(args.output_dir, max_sheet_tiles=args.tiles, gif_width=args.gif_width)


if __name__ == "__main__":
    main()
