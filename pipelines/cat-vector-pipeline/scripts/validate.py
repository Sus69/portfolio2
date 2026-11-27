"""Stages 4 & 6: Temporal consistency tracking and end-to-end SVG validation report."""

from __future__ import annotations

import argparse
import logging
import math
import re
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from lxml import etree

from .common import load_json, render_svg_to_rgba, save_json, sorted_frame_files

logger = logging.getLogger("cat_pipeline.validate")

_PATH_CMD_RE = re.compile(r"[MLHVCSQTAZmlhvcsqtaz]")


def _estimate_stroke_thickness(white_mask: np.ndarray) -> float:
    """Estimate median stroke width (px) of the white outline via distance transform."""
    if not np.any(white_mask):
        return 0.0
    dist = cv2.distanceTransform(white_mask, cv2.DIST_L2, 5)
    # Approximate medial-axis values by local 3x3 maxima on the distance map
    dil = cv2.dilate(dist, np.ones((3, 3), dtype=np.uint8))
    medial = (white_mask > 0) & (dist >= dil - 1e-4) & (dist > 0)
    vals = dist[medial]
    if len(vals) == 0:
        vals = dist[white_mask > 0]
    return round(float(2.0 * np.median(vals)), 3) if len(vals) > 0 else 0.0


def _inspect_svg_structure(svg_path: Path, expected_viewbox: str | None) -> dict[str, Any]:
    """Parse an SVG file to verify vector paths, viewBox, and absence of embedded raster images."""
    tree = etree.parse(str(svg_path))
    root = tree.getroot()
    viewbox = root.get("viewBox")
    images = root.findall(".//{*}image")
    paths = root.findall(".//{*}path")

    path_d_list = [p.get("d", "") for p in paths if p.get("d")]
    cmd_count = sum(len(_PATH_CMD_RE.findall(d)) for d in path_d_list)
    subpath_count = sum(d.upper().count("M") for d in path_d_list)
    fills = [p.get("fill") for p in paths]

    return {
        "valid_xml": True,
        "viewBox": viewbox,
        "consistent_viewBox": (viewbox == expected_viewbox) if expected_viewbox else bool(viewbox),
        "path_count": len(paths),
        "has_embedded_image": len(images) > 0,
        "missing_paths": len(path_d_list) == 0,
        "svg_command_count": cmd_count,
        "svg_subpath_count": subpath_count,
        "fills": fills,
    }


def _compute_iou(mask_a: np.ndarray, mask_b: np.ndarray) -> float:
    inter = int(np.logical_and(mask_a, mask_b).sum())
    union = int(np.logical_or(mask_a, mask_b).sum())
    return (inter / union) if union > 0 else 0.0


def _bbox_iou(b1: list[int], b2: list[int]) -> float:
    x0 = max(b1[0], b2[0])
    y0 = max(b1[1], b2[1])
    x1 = min(b1[0] + b1[2], b2[0] + b2[2])
    y1 = min(b1[1] + b1[3], b2[1] + b2[3])
    if x1 <= x0 or y1 <= y0:
        return 0.0
    inter = (x1 - x0) * (y1 - y0)
    a1 = b1[2] * b1[3]
    a2 = b2[2] * b2[3]
    union = a1 + a2 - inter
    return (inter / union) if union > 0 else 0.0


def validate_pipeline_output(output_dir: Path) -> dict[str, Any]:
    """Validate all extracted, segmented, and optimised SVG frames + temporal consistency."""
    manifest_path = output_dir / "manifest.json"
    seg_report_path = output_dir / "segmentation_report.json"
    opt_report_path = output_dir / "optimization_report.json"

    manifest = load_json(manifest_path) if manifest_path.exists() else {}
    seg_report = load_json(seg_report_path) if seg_report_path.exists() else {}
    opt_report = load_json(opt_report_path) if opt_report_path.exists() else {}

    png_files = sorted_frame_files(output_dir / "png", ".png")
    trans_files = sorted_frame_files(output_dir / "transparent", ".png")
    svg_files = sorted_frame_files(output_dir / "svg", ".svg")

    width = int(manifest.get("width") or 0)
    height = int(manifest.get("height") or 0)
    if (width == 0 or height == 0) and png_files:
        sample = cv2.imread(str(png_files[0]), cv2.IMREAD_UNCHANGED)
        if sample is not None:
            height, width = sample.shape[:2]
    expected_vb = f"0 0 {width} {height}" if (width > 0 and height > 0) else None

    seg_by_name = {f["filename"]: f for f in seg_report.get("frames", [])}
    opt_by_name = {f["filename"]: f for f in opt_report.get("frames", [])}

    logger.info("Validating %d SVG frames and temporal consistency...", len(svg_files))
    frame_metrics: list[dict[str, Any]] = []
    prev_fg_mask: np.ndarray | None = None
    prev_bbox: list[int] | None = None
    prev_centroid: list[float] | None = None
    prev_area: int | None = None

    for idx, png_path in enumerate(png_files, start=1):
        stem = png_path.stem
        svg_path = output_dir / "svg" / f"{stem}.svg"
        trans_path = output_dir / "transparent" / png_path.name
        seg_info = seg_by_name.get(png_path.name, {})
        opt_info = opt_by_name.get(svg_path.name, {})

        entry: dict[str, Any] = {
            "frame_number": idx,
            "filename": svg_path.name,
            "segmented": bool(seg_info.get("segmented", trans_path.exists())),
            "svg_exists": svg_path.exists(),
            "svg_bytes": svg_path.stat().st_size if svg_path.exists() else 0,
            "bytes_before_svgo": opt_info.get("bytes_before"),
            "issues": list(seg_info.get("failure_reasons", [])),
        }

        if not svg_path.exists():
            entry["issues"].append("missing_svg_file")
            frame_metrics.append(entry)
            continue

        try:
            struct = _inspect_svg_structure(svg_path, expected_vb)
        except Exception as exc:
            entry["issues"].append(f"invalid_svg_xml: {exc}")
            frame_metrics.append(entry)
            continue

        entry.update(struct)
        if struct["missing_paths"]:
            entry["issues"].append("missing_vector_paths")
        if struct["has_embedded_image"]:
            entry["issues"].append("contains_embedded_raster_image")
        if not struct["consistent_viewBox"]:
            entry["issues"].append(f"inconsistent_viewBox ({struct['viewBox']} != {expected_vb})")

        # Render final SVG to RGBA and compare with segmented transparent PNG
        rgba = render_svg_to_rgba(svg_path, width=width or None, height=height or None)
        alpha = rgba[:, :, 3]
        fg_mask = alpha >= 128

        # Transparent background correctness check
        h_r, w_r = alpha.shape
        corners_transparent = bool(
            alpha[0, 0] == 0 and alpha[0, w_r - 1] == 0 and alpha[h_r - 1, 0] == 0 and alpha[h_r - 1, w_r - 1] == 0
        )
        bg_alpha_leak_pct = 0.0
        svg_vs_seg_iou: float | None = None
        if trans_path.exists():
            seg_rgba = cv2.imread(str(trans_path), cv2.IMREAD_UNCHANGED)
            if seg_rgba is not None and seg_rgba.shape[:2] == (h_r, w_r):
                seg_fg = seg_rgba[:, :, 3] >= 128
                svg_vs_seg_iou = round(_compute_iou(fg_mask, seg_fg), 4)
                # Pixels well outside the segmented foreground (eroded background) should stay transparent
                k5 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
                strict_bg = cv2.erode((seg_rgba[:, :, 3] == 0).astype(np.uint8), k5) > 0
                if np.any(strict_bg):
                    bg_alpha_leak_pct = round(float((alpha[strict_bg] > 10).mean()) * 100.0, 4)

        # Black silhouette & white outline pixel presence in rendered SVG
        rgb_max = rgba[:, :, :3].max(axis=2)
        black_pixels = int(np.logical_and(fg_mask, rgb_max < 40).sum())
        white_mask = np.logical_and(fg_mask, rgba[:, :, :3].min(axis=2) > 215).astype(np.uint8)
        white_pixels = int(white_mask.sum())
        outline_thickness = _estimate_stroke_thickness(white_mask)

        ys, xs = np.where(fg_mask)
        if len(xs) > 0:
            bbox = [int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)]
            centroid = [round(float(xs.mean()), 2), round(float(ys.mean()), 2)]
        else:
            bbox = [0, 0, 0, 0]
            centroid = [0.0, 0.0]

        area = int(fg_mask.sum())
        contours, _ = cv2.findContours(fg_mask.astype(np.uint8), cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)

        displacement = None
        area_change_pct = None
        consecutive_iou = None
        bbox_iou_val = None
        if prev_centroid is not None and len(xs) > 0:
            displacement = round(math.hypot(centroid[0] - prev_centroid[0], centroid[1] - prev_centroid[1]), 3)
        if prev_area is not None and prev_area > 0:
            area_change_pct = round(abs(area - prev_area) / prev_area * 100.0, 3)
        if prev_fg_mask is not None:
            consecutive_iou = round(_compute_iou(fg_mask, prev_fg_mask), 4)
        if prev_bbox is not None and bbox[2] > 0 and prev_bbox[2] > 0:
            bbox_iou_val = round(_bbox_iou(bbox, prev_bbox), 4)

        if not corners_transparent or bg_alpha_leak_pct > 0.5:
            entry["issues"].append(f"background_transparency_leak (corners_ok={corners_transparent}, leak_pct={bg_alpha_leak_pct})")
        if black_pixels < 500:
            entry["issues"].append("missing_or_insufficient_black_silhouette")
        if white_pixels < 200:
            entry["issues"].append("missing_or_insufficient_white_outline")
        if svg_vs_seg_iou is not None and svg_vs_seg_iou < 0.90:
            entry["issues"].append(f"low_svg_fidelity_iou ({svg_vs_seg_iou})")

        entry.update(
            {
                "corners_transparent": corners_transparent,
                "bg_alpha_leak_pct": bg_alpha_leak_pct,
                "svg_vs_segmented_iou": svg_vs_seg_iou,
                "silhouette_area": area,
                "black_pixels": black_pixels,
                "white_pixels": white_pixels,
                "outline_thickness_px": outline_thickness,
                "bbox": bbox,
                "centroid": centroid,
                "rendered_contour_count": len(contours),
                "frame_displacement_px": displacement,
                "area_change_pct": area_change_pct,
                "consecutive_mask_iou": consecutive_iou,
                "consecutive_bbox_iou": bbox_iou_val,
            }
        )
        frame_metrics.append(entry)

        prev_fg_mask = fg_mask
        prev_bbox = bbox if bbox[2] > 0 else prev_bbox
        prev_centroid = centroid if len(xs) > 0 else prev_centroid
        prev_area = area if area > 0 else prev_area

    # Temporal anomaly detection across the whole clip
    valid_disps = [f["frame_displacement_px"] for f in frame_metrics if f.get("frame_displacement_px") is not None]
    valid_thicks = [f["outline_thickness_px"] for f in frame_metrics if f.get("outline_thickness_px", 0) > 0]
    valid_cmds = [f["svg_command_count"] for f in frame_metrics if f.get("svg_command_count", 0) > 0]
    valid_areas = [f["silhouette_area"] for f in frame_metrics if f.get("silhouette_area", 0) > 0]

    med_disp = float(np.median(valid_disps)) if valid_disps else 0.0
    med_thick = float(np.median(valid_thicks)) if valid_thicks else 0.0
    med_cmds = float(np.median(valid_cmds)) if valid_cmds else 0.0
    med_area = float(np.median(valid_areas)) if valid_areas else 0.0

    temporal_warnings: list[dict[str, Any]] = []
    for f in frame_metrics:
        if not f.get("svg_exists"):
            continue
        anomalies: list[str] = []
        disp = f.get("frame_displacement_px")
        if disp is not None and disp > max(25.0, med_disp * 4.5):
            anomalies.append(f"displacement_spike ({disp}px vs med {med_disp:.2f}px)")
        achg = f.get("area_change_pct")
        if achg is not None and achg > 15.0:
            anomalies.append(f"sudden_area_change ({achg}%)")
        biou = f.get("consecutive_bbox_iou")
        if biou is not None and biou < 0.72:
            anomalies.append(f"sudden_bbox_shift (bbox_iou={biou})")
        thick = f.get("outline_thickness_px", 0.0)
        if med_thick > 0 and abs(thick - med_thick) / med_thick > 0.35:
            anomalies.append(f"outline_thickness_anomaly ({thick}px vs med {med_thick:.2f}px)")
        cmds = f.get("svg_command_count", 0)
        if med_cmds > 0 and abs(cmds - med_cmds) / med_cmds > 0.50:
            anomalies.append(f"contour_complexity_spike ({cmds} vs med {int(med_cmds)})")
        if anomalies:
            f["temporal_anomalies"] = anomalies
            temporal_warnings.append({"frame_number": f["frame_number"], "filename": f["filename"], "anomalies": anomalies})
        else:
            f["temporal_anomalies"] = []

    extracted_count = int(manifest.get("extracted_frame_count") or len(png_files))
    segmented_count = int(seg_report.get("segmented_frames") or sum(1 for f in frame_metrics if f.get("segmented")))
    svg_ok_count = sum(1 for f in frame_metrics if not f["issues"])
    failed_frames = [
        {"frame_number": f["frame_number"], "filename": f["filename"], "issues": f["issues"]}
        for f in frame_metrics
        if f["issues"]
    ]

    sizes = [f["svg_bytes"] for f in frame_metrics if f["svg_bytes"] > 0]
    ious = [f["svg_vs_segmented_iou"] for f in frame_metrics if f.get("svg_vs_segmented_iou") is not None]

    report: dict[str, Any] = {
        "source_video": manifest.get("source_filename"),
        "canvas_dimensions": {"width": width, "height": height, "viewBox": expected_vb},
        "summary": {
            "total_extracted_frames": extracted_count,
            "successfully_segmented_frames": segmented_count,
            "segmentation_failed_frames": seg_report.get("failed_frames", []),
            "svg_generated_count": len(svg_files),
            "svg_validated_success_count": svg_ok_count,
            "svg_generation_success_rate_pct": round((svg_ok_count / extracted_count) * 100.0, 2) if extracted_count else 0.0,
            "failed_frame_count": len(failed_frames),
            "failed_frames": failed_frames,
            "temporal_warning_count": len(temporal_warnings),
            "temporal_warnings": temporal_warnings,
            "svg_size_bytes": {
                "total": int(sum(sizes)),
                "min": int(min(sizes)) if sizes else 0,
                "median": int(np.median(sizes)) if sizes else 0,
                "max": int(max(sizes)) if sizes else 0,
            },
            "mean_svg_vs_segmented_iou": round(float(np.mean(ious)), 4) if ious else None,
            "min_svg_vs_segmented_iou": round(float(min(ious)), 4) if ious else None,
            "temporal_stats": {
                "median_silhouette_area_px": int(med_area),
                "median_outline_thickness_px": round(med_thick, 3),
                "median_svg_command_count": int(med_cmds),
                "median_frame_displacement_px": round(med_disp, 3),
                "max_frame_displacement_px": round(float(max(valid_disps)), 3) if valid_disps else 0.0,
                "max_area_change_pct": round(
                    float(max(f["area_change_pct"] for f in frame_metrics if f.get("area_change_pct") is not None)), 3
                )
                if len(frame_metrics) > 1
                else 0.0,
            },
        },
        "frames": frame_metrics,
    }

    report_path = output_dir / "validation_report.json"
    save_json(report_path, report)
    logger.info(
        "Validation complete: %d/%d frames passed (success rate=%.2f%%, mean IoU=%.4f, temporal warnings=%d)",
        svg_ok_count,
        extracted_count,
        report["summary"]["svg_generation_success_rate_pct"],
        report["summary"]["mean_svg_vs_segmented_iou"] or 0.0,
        len(temporal_warnings),
    )
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate generated SVGs and temporal consistency.")
    parser.add_argument("output_dir", type=Path, help="Output directory containing svg/, transparent/, manifest.json")
    args = parser.parse_args()
    validate_pipeline_output(args.output_dir)


if __name__ == "__main__":
    main()
