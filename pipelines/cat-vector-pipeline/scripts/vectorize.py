"""Stage 3: Vectorise segmented cat masks into clean cubic-Bezier SVG frames using OpenCV and Potrace."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import potrace

from .common import save_json, sorted_frame_files
from .segment import MASK_BG, MASK_BODY, MASK_OUTLINE

logger = logging.getLogger("cat_pipeline.vectorize")


def _trace_binary_to_svg_path(
    binary_mask: np.ndarray,
    scale: float = 1.0,
    turdsize: int = 12,
    alphamax: float = 1.0,
    opttolerance: float = 0.25,
) -> tuple[str, int, int]:
    """Trace a 0/1 uint8 mask with Potrace into an SVG path `d` string.

    Returns (path_d, subpath_count, segment_count).
    """
    if not np.any(binary_mask):
        return "", 0, 0

    # potracer's Bitmap.__init__ inverts intensity, so pass 0 for foreground and 255 for background.
    img_u8 = np.where(binary_mask > 0, 0, 255).astype(np.uint8)
    bm = potrace.Bitmap(img_u8, blacklevel=0.5)
    traced_path = bm.trace(
        turdsize=turdsize,
        turnpolicy=potrace.POTRACE_TURNPOLICY_MINORITY,
        alphamax=alphamax,
        opticurve=True,
        opttolerance=opttolerance,
    )

    parts: list[str] = []
    subpath_count = 0
    segment_count = 0

    for curve in traced_path:
        subpath_count += 1
        sx = curve.start_point.x * scale
        sy = curve.start_point.y * scale
        parts.append(f"M{sx:.2f} {sy:.2f}")
        for seg in curve:
            segment_count += 1
            if seg.is_corner:
                cx = seg.c.x * scale
                cy = seg.c.y * scale
                ex = seg.end_point.x * scale
                ey = seg.end_point.y * scale
                parts.append(f"L{cx:.2f} {cy:.2f}L{ex:.2f} {ey:.2f}")
            else:
                c1x = seg.c1.x * scale
                c1y = seg.c1.y * scale
                c2x = seg.c2.x * scale
                c2y = seg.c2.y * scale
                ex = seg.end_point.x * scale
                ey = seg.end_point.y * scale
                parts.append(f"C{c1x:.2f} {c1y:.2f} {c2x:.2f} {c2y:.2f} {ex:.2f} {ey:.2f}")
        parts.append("Z")

    return "".join(parts), subpath_count, segment_count


def _extract_clean_silhouette_mask(
    body_mask: np.ndarray,
    strong_outline_1x: np.ndarray,
    min_component_area: int = 40,
    min_hole_area: int = 100,
) -> np.ndarray:
    """Build a smooth, pinhole-free black silhouette mask bounded safely inside the outer stroke."""
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    footprint = ((body_mask > 0) | (strong_outline_1x > 0)).astype(np.uint8)

    # Fill tiny internal raster pinholes while keeping genuine enclosed background pockets open.
    inv_fp = (footprint == 0).astype(np.uint8)
    nl, labels, stats, _ = cv2.connectedComponentsWithStats(inv_fp, connectivity=8)
    for lbl in range(1, nl):
        if int(stats[lbl, cv2.CC_STAT_AREA]) < min_hole_area:
            footprint[labels == lbl] = 1

    # Erode 1px from outer background with border replication so border-clipped limbs stay flush.
    sil = cv2.erode(footprint, k3, borderType=cv2.BORDER_REPLICATE)
    interior_safe = cv2.erode(body_mask, k3, borderType=cv2.BORDER_REPLICATE)
    sil = np.where((sil > 0) | (interior_safe > 0), 1, 0).astype(np.uint8)

    # Filter stray tiny silhouette specks using OpenCV connected components / contours.
    contours, hierarchy = cv2.findContours(sil, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if not contours:
        return np.zeros_like(sil, dtype=np.uint8)

    nl_s, lab_s, stats_s, _ = cv2.connectedComponentsWithStats(sil, connectivity=8)
    clean_sil = np.zeros_like(sil, dtype=np.uint8)
    for lbl in range(1, nl_s):
        if int(stats_s[lbl, cv2.CC_STAT_AREA]) >= min_component_area:
            clean_sil[lab_s == lbl] = 1
    return clean_sil


def _suppress_isolated_outline_flicker(
    outline_1x: np.ndarray,
    sil_mask: np.ndarray,
    prev_cat_mask: np.ndarray | None,
    next_cat_mask: np.ndarray | None,
    min_persistent_area: int = 8,
    flicker_area_thr: int = 30,
) -> np.ndarray:
    """Remove tiny disconnected outline dots and single-frame transient specks."""
    k_near = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (9, 9))
    near_sil = cv2.dilate(sil_mask, k_near) > 0

    nl, labels, stats, _ = cv2.connectedComponentsWithStats(outline_1x, connectivity=8)
    if nl <= 1:
        return outline_1x

    temporal_support: np.ndarray | None = None
    if prev_cat_mask is not None or next_cat_mask is not None:
        support = np.zeros_like(outline_1x, dtype=np.uint8)
        if prev_cat_mask is not None:
            support |= (prev_cat_mask != MASK_BG).astype(np.uint8)
        if next_cat_mask is not None:
            support |= (next_cat_mask != MASK_BG).astype(np.uint8)
        temporal_support = cv2.dilate(support, k_near) > 0

    cleaned = np.zeros_like(outline_1x, dtype=np.uint8)
    for lbl in range(1, nl):
        area = int(stats[lbl, cv2.CC_STAT_AREA])
        if area < min_persistent_area:
            continue
        comp = labels == lbl
        # Drop specks that lie far away from the silhouette.
        if not np.any(comp & near_sil):
            continue
        # Drop tiny single-frame artifacts that have zero temporal overlap with adjacent frames.
        if area < flicker_area_thr and temporal_support is not None and not np.any(comp & temporal_support):
            continue
        cleaned[comp] = 1
    return cleaned


def vectorize_frame(
    gray: np.ndarray,
    label_mask: np.ndarray,
    prev_mask: np.ndarray | None = None,
    next_mask: np.ndarray | None = None,
    outline_threshold: int = 105,
    supersample: int = 2,
    opttolerance_sil: float = 0.30,
    opttolerance_out: float = 0.25,
) -> tuple[str, dict[str, Any]]:
    """Vectorise a single segmented frame into an SVG document string and metrics."""
    h, w = label_mask.shape
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

    body_mask = (label_mask == MASK_BODY).astype(np.uint8)
    outline_region = (label_mask == MASK_OUTLINE).astype(np.uint8)

    outline_dil = cv2.dilate(outline_region, k3)
    outline_gray = np.where(outline_dil > 0, gray, 0).astype(np.uint8)
    out_1x = (outline_gray >= outline_threshold).astype(np.uint8)

    sil_1x = _extract_clean_silhouette_mask(body_mask, out_1x)
    out_1x_clean = _suppress_isolated_outline_flicker(out_1x, sil_1x, prev_mask, next_mask)

    # Mask outline gray to cleaned components before supersampling so removed specks stay removed.
    clean_outline_dil = cv2.dilate(out_1x_clean, k3)
    outline_gray_clean = np.where(clean_outline_dil > 0, outline_gray, 0).astype(np.float32)

    scale = 1.0 / float(supersample)
    target_size = (w * supersample, h * supersample)

    sil_blur = cv2.GaussianBlur(sil_1x.astype(np.float32) * 255.0, (3, 3), 0.7)
    sil_up = cv2.resize(sil_blur, target_size, interpolation=cv2.INTER_CUBIC)
    sil_bin = (sil_up >= 128.0).astype(np.uint8)

    out_blur = cv2.GaussianBlur(outline_gray_clean, (3, 3), 0.45)
    out_up = cv2.resize(out_blur, target_size, interpolation=cv2.INTER_CUBIC)
    out_bin = (out_up >= float(outline_threshold)).astype(np.uint8)

    turd_mult = supersample * supersample
    d_sil, sil_subpaths, sil_segments = _trace_binary_to_svg_path(
        sil_bin,
        scale=scale,
        turdsize=6 * turd_mult,
        alphamax=1.0,
        opttolerance=opttolerance_sil,
    )
    d_out, out_subpaths, out_segments = _trace_binary_to_svg_path(
        out_bin,
        scale=scale,
        turdsize=3 * turd_mult,
        alphamax=1.0,
        opttolerance=opttolerance_out,
    )

    lines = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" width="{w}" height="{h}">'
    ]
    if d_sil:
        lines.append(f'  <path id="cat-silhouette" d="{d_sil}" fill="#000000" fill-rule="evenodd"/>')
    if d_out:
        lines.append(f'  <path id="cat-outline" d="{d_out}" fill="#FFFFFF" fill-rule="evenodd"/>')
    lines.append("</svg>\n")
    svg_content = "\n".join(lines)

    metrics = {
        "width": w,
        "height": h,
        "has_silhouette_path": bool(d_sil),
        "has_outline_path": bool(d_out),
        "silhouette_subpaths": sil_subpaths,
        "silhouette_segments": sil_segments,
        "outline_subpaths": out_subpaths,
        "outline_segments": out_segments,
        "total_segments": sil_segments + out_segments,
        "raw_bytes": len(svg_content.encode("utf-8")),
    }
    return svg_content, metrics


def vectorize_frames(
    output_dir: Path,
    outline_threshold: int = 105,
    supersample: int = 2,
) -> dict[str, Any]:
    """Vectorise all segmented frames in output_dir into output_dir/svg/frame_XXXX.svg."""
    png_dir = output_dir / "png"
    masks_dir = output_dir / "masks"
    svg_dir = output_dir / "svg"
    svg_dir.mkdir(parents=True, exist_ok=True)
    for stale in svg_dir.glob("frame_*.svg"):
        stale.unlink()

    mask_files = sorted_frame_files(masks_dir, ".png")
    if not mask_files:
        raise FileNotFoundError(f"No segmented masks found in {masks_dir}")

    n = len(mask_files)
    logger.info("Vectorising %d frames with Potrace (supersample=%dx)...", n, supersample)

    # Stream prev / cur / next masks incrementally so memory stays O(1).
    prev_mask: np.ndarray | None = None
    cur_mask: np.ndarray | None = cv2.imread(str(mask_files[0]), cv2.IMREAD_GRAYSCALE)
    next_mask: np.ndarray | None = cv2.imread(str(mask_files[1]), cv2.IMREAD_GRAYSCALE) if n > 1 else None

    frame_metrics: list[dict[str, Any]] = []
    failed_frames: list[str] = []

    for idx, m_path in enumerate(mask_files):
        png_path = png_dir / m_path.name
        img = cv2.imread(str(png_path), cv2.IMREAD_COLOR)
        if img is None or cur_mask is None:
            failed_frames.append(m_path.name)
            frame_metrics.append({"frame_number": idx + 1, "filename": m_path.name, "vectorized": False})
        else:
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
            svg_text, metrics = vectorize_frame(
                gray=gray,
                label_mask=cur_mask,
                prev_mask=prev_mask,
                next_mask=next_mask,
                outline_threshold=outline_threshold,
                supersample=supersample,
            )
            svg_path = svg_dir / f"{m_path.stem}.svg"
            svg_path.write_text(svg_text, encoding="utf-8")

            ok = metrics["has_silhouette_path"] and metrics["has_outline_path"]
            if not ok:
                failed_frames.append(svg_path.name)
                logger.warning("Frame %s missing silhouette or outline vector path", svg_path.name)

            frame_metrics.append(
                {
                    "frame_number": idx + 1,
                    "filename": svg_path.name,
                    "vectorized": ok,
                    **metrics,
                }
            )

        prev_mask = cur_mask
        cur_mask = next_mask
        next_mask = cv2.imread(str(mask_files[idx + 2]), cv2.IMREAD_GRAYSCALE) if (idx + 2) < n else None

    summary = {
        "total_frames": n,
        "vectorized_frames": n - len(failed_frames),
        "failed_frames": failed_frames,
        "supersample": supersample,
        "outline_threshold": outline_threshold,
        "frames": frame_metrics,
    }
    save_json(output_dir / "vectorization_report.json", summary)
    logger.info(
        "Vectorisation complete: %d/%d SVGs created (%d failed)",
        summary["vectorized_frames"],
        summary["total_frames"],
        len(failed_frames),
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Vectorise segmented frames into SVG files.")
    parser.add_argument("output_dir", type=Path, help="Output directory containing png/ and masks/")
    parser.add_argument("--outline-thr", type=int, default=105, help="Outline binarization threshold")
    parser.add_argument("--supersample", type=int, default=2, help="Supersampling factor before Potrace")
    args = parser.parse_args()
    vectorize_frames(args.output_dir, outline_threshold=args.outline_thr, supersample=args.supersample)


if __name__ == "__main__":
    main()
