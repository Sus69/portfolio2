"""Stage 2: Cat segmentation using hysteresis white-outline extraction, repair, and flood-fill."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from .common import save_json, sorted_frame_files

logger = logging.getLogger("cat_pipeline.segment")

# Label values stored in single-channel mask PNGs (0=bg, 128=cat body, 255=white outline)
MASK_BG = 0
MASK_BODY = 128
MASK_OUTLINE = 255


def extract_hysteresis_outline(
    gray: np.ndarray,
    strong_thr: int = 95,
    weak_thr: int = 24,
    min_component_px: int = 6,
) -> np.ndarray:
    """Extract white outline pixels via two-threshold hysteresis connected to strong strokes.

    Suppresses low-intensity static watermarks (<=85) and faint floor reflections (<=20)
    while retaining faint anti-aliased stroke segments connected to bright outlines.
    """
    strong = (gray >= strong_thr).astype(np.uint8)
    weak = (gray >= weak_thr).astype(np.uint8)

    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(weak, connectivity=8)
    if num_labels <= 1:
        return np.zeros_like(gray, dtype=np.uint8)

    hit_labels = np.unique(labels[strong > 0])
    hit_labels = hit_labels[(hit_labels > 0)]
    if len(hit_labels) == 0:
        return np.zeros_like(gray, dtype=np.uint8)

    keep = [
        int(lbl)
        for lbl in hit_labels
        if int(stats[lbl, cv2.CC_STAT_AREA]) >= min_component_px
    ]
    if not keep:
        return np.zeros_like(gray, dtype=np.uint8)

    return np.isin(labels, keep).astype(np.uint8) * 255


def bridge_border_gaps(outline_mask: np.ndarray, max_gap: int = 120) -> tuple[np.ndarray, bool]:
    """Bridge narrow gaps along frame edges where limbs or tails clip the image border."""
    h, w = outline_mask.shape
    repaired = outline_mask.copy()
    did_bridge = False

    def _find_gaps(band_1d: np.ndarray) -> list[tuple[int, int]]:
        idx = np.where(band_1d > 0)[0]
        if len(idx) < 2:
            return []
        runs: list[tuple[int, int]] = []
        start = prev = int(idx[0])
        for pos in idx[1:]:
            p = int(pos)
            if p == prev + 1:
                prev = p
            else:
                runs.append((start, prev))
                start = prev = p
        runs.append((start, prev))
        gaps: list[tuple[int, int]] = []
        for i in range(len(runs) - 1):
            g0 = runs[i][1] + 1
            g1 = runs[i + 1][0] - 1
            if 1 <= (g1 - g0 + 1) <= max_gap:
                gaps.append((g0, g1))
        return gaps

    for row_idx in (0, h - 1):
        band = (
            np.maximum(outline_mask[0, :], outline_mask[min(1, h - 1), :])
            if row_idx == 0
            else np.maximum(outline_mask[h - 1, :], outline_mask[max(0, h - 2), :])
        )
        for g0, g1 in _find_gaps(band):
            repaired[row_idx, max(0, g0 - 1) : min(w, g1 + 2)] = 255
            did_bridge = True

    for col_idx in (0, w - 1):
        band = (
            np.maximum(outline_mask[:, 0], outline_mask[:, min(1, w - 1)])
            if col_idx == 0
            else np.maximum(outline_mask[:, w - 1], outline_mask[:, max(0, w - 2)])
        )
        for g0, g1 in _find_gaps(band):
            repaired[max(0, g0 - 1) : min(h, g1 + 2), col_idx] = 255
            did_bridge = True

    return repaired, did_bridge


def flood_fill_enclosed(closed_outline: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Flood-fill from a 1px black exterior border to separate exterior vs enclosed regions."""
    h, w = closed_outline.shape
    padded = np.zeros((h + 2, w + 2), dtype=np.uint8)
    padded[1:-1, 1:-1] = closed_outline
    flooded = padded.copy()
    cv2.floodFill(flooded, None, (0, 0), 128)
    exterior = (flooded[1:-1, 1:-1] == 128).astype(np.uint8)
    enclosed = (flooded[1:-1, 1:-1] == 0).astype(np.uint8)
    return exterior, enclosed


def _bridge_endpoint_gaps(outline_mask: np.ndarray, max_dist: float = 20.0) -> tuple[np.ndarray, bool]:
    """Connect nearby open outline endpoints if morphological closing still leaves a leak."""
    # Find tips of 1-pixel thinned skeleton (or binary boundary endpoints)
    binary = (outline_mask > 0).astype(np.uint8)
    # Use distance-based endpoint approximation via hit-or-miss / neighbor count on eroded/thinned mask
    if hasattr(cv2, "ximgproc") and hasattr(cv2.ximgproc, "thinning"):
        skel = (cv2.ximgproc.thinning(binary * 255) > 0).astype(np.uint8)
    else:
        # Morphological Zhang-Suen-like skeleton fallback
        skel = np.zeros_like(binary)
        temp = binary.copy()
        k_cross = cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3))
        while cv2.countNonZero(temp) > 0:
            eroded = cv2.erode(temp, k_cross)
            opened = cv2.dilate(eroded, k_cross)
            skel = np.bitwise_or(skel, cv2.subtract(temp, opened))
            temp = eroded

    kernel_nb = np.array([[1, 1, 1], [1, 0, 1], [1, 1, 1]], dtype=np.uint8)
    neighbors = cv2.filter2D(skel, cv2.CV_8U, kernel_nb, borderType=cv2.BORDER_CONSTANT)
    ey, ex = np.where((skel == 1) & (neighbors == 1))
    if len(ex) < 2:
        return outline_mask, False

    pts = np.column_stack([ex, ey]).astype(np.float32)
    repaired = outline_mask.copy()
    did_draw = False
    # Connect pairs of nearby endpoints that aren't already directly connected in binary
    num_comp, comp_labels = cv2.connectedComponents(binary, connectivity=8)
    diff = pts[:, None, :] - pts[None, :, :]
    dists = np.hypot(diff[..., 0], diff[..., 1])
    for i in range(len(pts)):
        dists[i, i] = np.inf
        j = int(np.argmin(dists[i]))
        d = float(dists[i, j])
        if d <= max_dist:
            p1 = (int(pts[i, 0]), int(pts[i, 1]))
            p2 = (int(pts[j, 0]), int(pts[j, 1]))
            # Bridge if endpoints come from different components or span a real gap > 3px
            if d >= 3.0 and (comp_labels[p1[1], p1[0]] != comp_labels[p2[1], p2[0]] or d <= 14.0):
                cv2.line(repaired, p1, p2, 255, thickness=2, lineType=cv2.LINE_8)
                did_draw = True
    return repaired, did_draw


def _compose_rgba_frame(
    gray: np.ndarray,
    raw_outline: np.ndarray,
    body_mask: np.ndarray,
    exterior_mask: np.ndarray,
) -> np.ndarray:
    """Combine solid black cat silhouette and anti-aliased white outline over transparent background."""
    h, w = gray.shape
    rgba = np.zeros((h, w, 4), dtype=np.uint8)

    # Solid black interior silhouette
    body = body_mask > 0
    rgba[body] = (0, 0, 0, 255)

    # Outline pixels: differentiate outer edge (fades into transparency) vs inner edge (fades into black)
    outline = raw_outline > 0
    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    near_ext = cv2.dilate(exterior_mask.astype(np.uint8), k3) > 0
    near_body = cv2.dilate(body.astype(np.uint8), k3) > 0

    outer_edge = outline & near_ext & (~near_body)
    inner_or_mid = outline & (~outer_edge)

    # Inner / solid outline pixels are opaque (blended smoothly against black interior)
    g_vals = gray.astype(np.uint8)
    rgba[inner_or_mid, 0] = g_vals[inner_or_mid]
    rgba[inner_or_mid, 1] = g_vals[inner_or_mid]
    rgba[inner_or_mid, 2] = g_vals[inner_or_mid]
    rgba[inner_or_mid, 3] = 255

    # Outer anti-aliased white fringe uses white RGB with luminance-based alpha (no dark halo)
    rgba[outer_edge, 0] = 255
    rgba[outer_edge, 1] = 255
    rgba[outer_edge, 2] = 255
    rgba[outer_edge, 3] = np.clip(gray[outer_edge].astype(np.int32), 0, 255).astype(np.uint8)

    # Drop completely isolated tiny outline specks far from the main body
    cat_union = (rgba[:, :, 3] > 0).astype(np.uint8)
    nl, lab, stats, _ = cv2.connectedComponentsWithStats(cat_union, connectivity=8)
    if nl > 2:
        main_lbl = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
        main_area = int(stats[main_lbl, cv2.CC_STAT_AREA])
        for lbl in range(1, nl):
            if lbl == main_lbl:
                continue
            area = int(stats[lbl, cv2.CC_STAT_AREA])
            if area < max(25, int(main_area * 0.0003)):
                rgba[lab == lbl] = (0, 0, 0, 0)

    return rgba


def _repair_mask_if_leaking(
    raw_outline: np.ndarray,
    initial_closed: np.ndarray,
    initial_ext: np.ndarray,
    initial_enc: np.ndarray,
    expected_area: float,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, dict[str, Any]]:
    """Apply targeted border-gap and progressive morphological repair on leaking frames."""
    repair_info: dict[str, Any] = {"kernel_size": 3, "border_bridged": False, "endpoint_bridged": False}
    min_valid_area = max(4000.0, expected_area * 0.45)

    if float(initial_enc.sum()) >= min_valid_area:
        return initial_closed, initial_ext, initial_enc, repair_info

    # 1. Try border-span bridging first (handles limbs/tails clipped by frame borders)
    bridged, did_b = bridge_border_gaps(initial_closed, max_gap=120)
    if did_b:
        ext, enc = flood_fill_enclosed(bridged)
        if float(enc.sum()) >= min_valid_area:
            repair_info["border_bridged"] = True
            return bridged, ext, enc, repair_info

    # 2. Try progressive morphological closing kernels (5, 7, 9, 11) + border bridging
    for ksz in (5, 7, 9, 11):
        ker = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (ksz, ksz))
        closed = cv2.morphologyEx(raw_outline, cv2.MORPH_CLOSE, ker)
        ext, enc = flood_fill_enclosed(closed)
        if float(enc.sum()) >= min_valid_area:
            repair_info["kernel_size"] = ksz
            return closed, ext, enc, repair_info
        bridged, did_b = bridge_border_gaps(closed, max_gap=120)
        if did_b:
            ext, enc = flood_fill_enclosed(bridged)
            if float(enc.sum()) >= min_valid_area:
                repair_info["kernel_size"] = ksz
                repair_info["border_bridged"] = True
                return bridged, ext, enc, repair_info

    # 3. Last-resort local endpoint bridging
    ep_mask, did_ep = _bridge_endpoint_gaps(initial_closed, max_dist=22.0)
    if did_ep:
        k5 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (5, 5))
        ep_closed = cv2.morphologyEx(ep_mask, cv2.MORPH_CLOSE, k5)
        ep_closed, did_b = bridge_border_gaps(ep_closed, max_gap=120)
        ext, enc = flood_fill_enclosed(ep_closed)
        if float(enc.sum()) >= min_valid_area:
            repair_info["kernel_size"] = 5
            repair_info["border_bridged"] = did_b
            repair_info["endpoint_bridged"] = True
            return ep_closed, ext, enc, repair_info

    return initial_closed, initial_ext, initial_enc, repair_info


def _exterior_from_label_mask(label_mask: np.ndarray) -> np.ndarray:
    """Return strictly border-connected exterior background (0/1 uint8) from a ternary mask."""
    non_bg = (label_mask != MASK_BG).astype(np.uint8) * 255
    ext, _ = flood_fill_enclosed(non_bg)
    return ext


def _filter_enclosed_air_pockets(
    mask_paths: list[Path],
    min_pocket_area: int = 200,
) -> list[list[dict[str, Any]]]:
    """Identify and remove enclosed background air pockets (e.g. tail/leg loops) via bidirectional pass.

    Streams mask files sequentially from disk (holding at most 2 frames in RAM at once) so
    long videos remain memory-bounded.
    """
    n = len(mask_paths)
    pockets_per_frame: list[list[dict[str, Any]]] = [[] for _ in range(n)]
    if n < 2:
        return pockets_per_frame

    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    k_reach = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (15, 15))

    for direction in ("forward", "backward"):
        indices = range(1, n) if direction == "forward" else range(n - 2, -1, -1)
        prev_idx = 0 if direction == "forward" else n - 1
        prev_mask = cv2.imread(str(mask_paths[prev_idx]), cv2.IMREAD_GRAYSCALE)
        prev_ext = _exterior_from_label_mask(prev_mask)

        for t in indices:
            cur_mask = cv2.imread(str(mask_paths[t]), cv2.IMREAD_GRAYSCALE)
            cur_body = (cur_mask == MASK_BODY).astype(np.uint8)
            cur_ext = _exterior_from_label_mask(cur_mask)

            nl, labels, stats, _ = cv2.connectedComponentsWithStats(cur_body)
            if nl > 2:
                main_lbl = 1 + int(np.argmax(stats[1:, cv2.CC_STAT_AREA]))
                ref_ext = prev_ext > 0
                ref_cat = (prev_mask != MASK_BG) & (~ref_ext)
                ext_reach = cv2.dilate(cur_ext, k_reach)

                changed = False
                for lbl in range(1, nl):
                    if lbl == main_lbl:
                        continue
                    area = int(stats[lbl, cv2.CC_STAT_AREA])
                    if area < min_pocket_area:
                        continue

                    comp = labels == lbl
                    comp_u8 = comp.astype(np.uint8)
                    ring = cv2.dilate(comp_u8, k3) - comp_u8
                    ext_adj = float(ext_reach[ring > 0].mean()) if np.any(ring) else 0.0
                    if ext_adj > 0.08:
                        continue

                    overlap_ext = float(ref_ext[comp].mean())
                    overlap_cat = float(ref_cat[comp].mean())
                    if overlap_ext > 0.65 and overlap_cat < 0.25:
                        cur_mask[comp] = MASK_BG
                        cur_ext[comp] = 1
                        changed = True
                        pockets_per_frame[t].append(
                            {
                                "direction": direction,
                                "area": area,
                                "overlap_ext": round(overlap_ext, 4),
                                "overlap_cat": round(overlap_cat, 4),
                            }
                        )
                if changed:
                    cv2.imwrite(str(mask_paths[t]), cur_mask)
            prev_mask = cur_mask
            prev_ext = cur_ext

    return pockets_per_frame


def segment_frames(
    output_dir: Path,
    strong_thr: int = 95,
    weak_thr: int = 24,
) -> dict[str, Any]:
    """Run Stage 2 segmentation on extracted PNG frames in output_dir/png.

    Produces:
      - output_dir/masks/frame_XXXX.png (ternary label mask: 0=bg, 128=body, 255=outline)
      - output_dir/transparent/frame_XXXX.png (RGBA transparent image: #000000 body, #FFFFFF outline)
      - output_dir/segmentation_report.json
    """
    png_dir = output_dir / "png"
    masks_dir = output_dir / "masks"
    trans_dir = output_dir / "transparent"
    masks_dir.mkdir(parents=True, exist_ok=True)
    trans_dir.mkdir(parents=True, exist_ok=True)

    for folder in (masks_dir, trans_dir):
        for stale in folder.glob("frame_*.png"):
            stale.unlink()

    png_files = sorted_frame_files(png_dir, ".png")
    if not png_files:
        raise FileNotFoundError(f"No PNG frames found in {png_dir}")

    k3 = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))

    # Pass 1: Extract raw outline and baseline k=3 enclosure sequentially (O(1) RAM).
    pass1_records: list[dict[str, Any]] = []
    mask_paths: list[Path] = []
    outline_paths_tmp: list[Path] = []

    logger.info("Segmenting %d frames (Pass 1: outline extraction & enclosure)...", len(png_files))
    for png_path in png_files:
        img = cv2.imread(str(png_path), cv2.IMREAD_COLOR)
        if img is None:
            raise RuntimeError(f"Failed to read extracted frame: {png_path}")
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        raw_outline = extract_hysteresis_outline(gray, strong_thr=strong_thr, weak_thr=weak_thr)
        closed = cv2.morphologyEx(raw_outline, cv2.MORPH_CLOSE, k3)
        ext, enc = flood_fill_enclosed(closed)

        m_path = masks_dir / png_path.name
        label_mask = np.zeros_like(gray, dtype=np.uint8)
        label_mask[enc > 0] = MASK_BODY
        # Fill 1-2px k=3 closed outline gaps with MASK_BODY so the silhouette stays watertight
        gap_fill = (closed > 0) & (raw_outline == 0) & (ext == 0)
        label_mask[gap_fill] = MASK_BODY
        label_mask[raw_outline > 0] = MASK_OUTLINE
        cv2.imwrite(str(m_path), label_mask)

        mask_paths.append(m_path)
        pass1_records.append(
            {
                "filename": png_path.name,
                "initial_area": int(enc.sum()),
                "outline_pixels": int((raw_outline > 0).sum()),
            }
        )

    areas_p1 = [r["initial_area"] for r in pass1_records]
    valid_candidates = [a for a in areas_p1 if a > 5000]
    median_area = float(np.median(valid_candidates if valid_candidates else areas_p1))

    # Pass 2: Repair any leaking frames using border-gap & progressive contour repair.
    repair_logs: list[dict[str, Any]] = []
    for idx, png_path in enumerate(png_files):
        rec = pass1_records[idx]
        if rec["initial_area"] >= max(4000.0, median_area * 0.45):
            repair_logs.append({"kernel_size": 3, "border_bridged": False, "endpoint_bridged": False})
            continue

        img = cv2.imread(str(png_path), cv2.IMREAD_COLOR)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        raw_outline = extract_hysteresis_outline(gray, strong_thr=strong_thr, weak_thr=weak_thr)
        closed = cv2.morphologyEx(raw_outline, cv2.MORPH_CLOSE, k3)
        ext, enc = flood_fill_enclosed(closed)
        rep_closed, rep_ext, rep_enc, r_info = _repair_mask_if_leaking(
            raw_outline, closed, ext, enc, expected_area=median_area
        )

        # Keep raw_outline crisp for visual fidelity; set enclosed interior (and any border-cut seam)
        # as MASK_BODY so clipped limbs reach the frame edge cleanly without a synthetic white cap.
        label_mask = np.zeros_like(gray, dtype=np.uint8)
        label_mask[rep_enc > 0] = MASK_BODY
        gap_fill = (rep_closed > 0) & (raw_outline == 0) & (rep_ext == 0)
        label_mask[gap_fill] = MASK_BODY
        label_mask[raw_outline > 0] = MASK_OUTLINE
        cv2.imwrite(str(mask_paths[idx]), label_mask)
        repair_logs.append(r_info)
        logger.info(
            "Repaired frame %s: area %d -> %d (k=%s, border_bridged=%s, ep_bridged=%s)",
            png_path.name,
            rec["initial_area"],
            int(rep_enc.sum()),
            r_info["kernel_size"],
            r_info["border_bridged"],
            r_info["endpoint_bridged"],
        )

    # Pass 3: Bidirectional temporal filtering for enclosed background air pockets.
    pockets_per_frame = _filter_enclosed_air_pockets(mask_paths, min_pocket_area=200)

    # Pass 4: Compose final RGBA transparent frames and validate segmentation confidence.
    frame_reports: list[dict[str, Any]] = []
    # Recompute median after repair
    repaired_areas: list[int] = []
    for m_path in mask_paths:
        m = cv2.imread(str(m_path), cv2.IMREAD_GRAYSCALE)
        repaired_areas.append(int((m == MASK_BODY).sum()))
    post_median = float(np.median(repaired_areas)) if repaired_areas else 0.0

    failed_frames: list[str] = []
    for idx, png_path in enumerate(png_files):
        img = cv2.imread(str(png_path), cv2.IMREAD_COLOR)
        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape
        m = cv2.imread(str(mask_paths[idx]), cv2.IMREAD_GRAYSCALE)

        body_mask = (m == MASK_BODY).astype(np.uint8)
        outline_mask = (m == MASK_OUTLINE).astype(np.uint8)
        ext_mask = (m == MASK_BG).astype(np.uint8)

        rgba = _compose_rgba_frame(gray, outline_mask * 255, body_mask, ext_mask)
        cv2.imwrite(str(trans_dir / png_path.name), rgba)

        fg = (rgba[:, :, 3] > 0).astype(np.uint8)
        fg_area = int(fg.sum())
        body_area = int(body_mask.sum())
        outline_area = int(outline_mask.sum())

        ys, xs = np.where(fg > 0)
        if len(xs) > 0:
            bbox = [int(xs.min()), int(ys.min()), int(xs.max() - xs.min() + 1), int(ys.max() - ys.min() + 1)]
            centroid = [round(float(xs.mean()), 2), round(float(ys.mean()), 2)]
        else:
            bbox = [0, 0, 0, 0]
            centroid = [0.0, 0.0]

        # Confidence & failure validation checks
        failure_reasons: list[str] = []
        if body_area == 0 or fg_area == 0:
            failure_reasons.append("empty_silhouette")
        elif post_median > 0 and body_area < post_median * 0.30:
            failure_reasons.append(f"silhouette_leak_or_collapse (body_area={body_area}, median={int(post_median)})")
        if outline_area < 100:
            failure_reasons.append("missing_white_outline")
        if fg_area > h * w * 0.75:
            failure_reasons.append("inverted_background_fill")
        if len(xs) > 0:
            touches_edges = sum([bbox[0] <= 0, bbox[1] <= 0, bbox[0] + bbox[2] >= w, bbox[1] + bbox[3] >= h])
            if touches_edges >= 3:
                failure_reasons.append(f"bbox_touches_{touches_edges}_edges")

        ok = len(failure_reasons) == 0
        if not ok:
            failed_frames.append(png_path.name)
            logger.warning("Frame %s failed segmentation validation: %s", png_path.name, failure_reasons)

        frame_reports.append(
            {
                "frame_number": idx + 1,
                "filename": png_path.name,
                "segmented": ok,
                "failure_reasons": failure_reasons,
                "body_area": body_area,
                "outline_area": outline_area,
                "foreground_area": fg_area,
                "bbox": bbox,
                "centroid": centroid,
                "repair": repair_logs[idx],
                "air_pockets_removed": pockets_per_frame[idx],
            }
        )

    summary = {
        "total_frames": len(png_files),
        "segmented_frames": len(png_files) - len(failed_frames),
        "failed_frames": failed_frames,
        "median_body_area": int(post_median),
        "strong_threshold": strong_thr,
        "weak_threshold": weak_thr,
        "frames": frame_reports,
    }
    save_json(output_dir / "segmentation_report.json", summary)
    logger.info(
        "Segmentation complete: %d/%d frames succeeded (%d failed)",
        summary["segmented_frames"],
        summary["total_frames"],
        len(failed_frames),
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Segment cat silhouette and white outline from extracted frames.")
    parser.add_argument("output_dir", type=Path, help="Output directory containing png/ frames")
    parser.add_argument("--strong-thr", type=int, default=95, help="Strong outline pixel threshold")
    parser.add_argument("--weak-thr", type=int, default=24, help="Weak hysteresis pixel threshold")
    args = parser.parse_args()
    segment_frames(args.output_dir, strong_thr=args.strong_thr, weak_thr=args.weak_thr)


if __name__ == "__main__":
    main()
