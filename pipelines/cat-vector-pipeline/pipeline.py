"""Automated raster-to-vector pipeline converting black-cat outline MP4s into optimised SVG sequences."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

from scripts.common import configure_logging
from scripts.extract import extract_frames
from scripts.optimize import optimize_svgs
from scripts.preview import generate_previews_and_sheets
from scripts.segment import segment_frames
from scripts.validate import validate_pipeline_output
from scripts.vectorize import vectorize_frames


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Convert an AI-generated cat animation MP4 into clean, optimised individual SVG frames."
    )
    parser.add_argument("video", type=Path, help="Path to input MP4 video file")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Output directory (default: output/<video_stem>)",
    )
    parser.add_argument(
        "--fps",
        type=float,
        default=None,
        help="Optional target FPS override (default: preserve original frame rate and timestamps)",
    )
    parser.add_argument(
        "--strong-thr",
        type=int,
        default=95,
        help="Strong white-outline threshold (0-255, default: 95)",
    )
    parser.add_argument(
        "--weak-thr",
        type=int,
        default=24,
        help="Weak hysteresis outline threshold (0-255, default: 24)",
    )
    parser.add_argument(
        "--outline-thr",
        type=int,
        default=105,
        help="Vectorisation threshold for white outline (0-255, default: 105)",
    )
    parser.add_argument(
        "--supersample",
        type=int,
        default=2,
        help="Supersampling factor before Potrace tracing (default: 2)",
    )
    parser.add_argument(
        "--skip-optimize",
        action="store_true",
        help="Skip SVGO optimisation step",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging",
    )
    return parser.parse_args(argv)


def run_pipeline(args: argparse.Namespace) -> int:
    logger = configure_logging(verbose=args.verbose)
    video_path = args.video.resolve()
    if not video_path.exists():
        logger.error("Input video not found: %s", video_path)
        return 1

    output_dir = args.output if args.output is not None else (Path("output") / video_path.stem)
    output_dir.mkdir(parents=True, exist_ok=True)

    t_start = time.perf_counter()
    logger.info("Starting Cat Vector Animation Pipeline")
    logger.info("Input : %s", video_path)
    logger.info("Output: %s", output_dir.resolve())

    # Stage 1: Video frame extraction
    t0 = time.perf_counter()
    manifest = extract_frames(video_path, output_dir, fps=args.fps)
    logger.info("Stage 1 (Extract) finished in %.2fs", time.perf_counter() - t0)

    # Stage 2: Cat segmentation (hysteresis outline + repair + flood-fill + air-pocket removal)
    t0 = time.perf_counter()
    seg_summary = segment_frames(output_dir, strong_thr=args.strong_thr, weak_thr=args.weak_thr)
    logger.info("Stage 2 (Segment) finished in %.2fs", time.perf_counter() - t0)

    # Stage 3: Potrace vectorisation
    t0 = time.perf_counter()
    vec_summary = vectorize_frames(
        output_dir,
        outline_threshold=args.outline_thr,
        supersample=args.supersample,
    )
    logger.info("Stage 3 (Vectorise) finished in %.2fs", time.perf_counter() - t0)

    # Stage 5: SVGO optimisation
    if not args.skip_optimize:
        t0 = time.perf_counter()
        opt_summary = optimize_svgs(output_dir)
        logger.info("Stage 5 (Optimise) finished in %.2fs", time.perf_counter() - t0)
    else:
        opt_summary = None
        logger.info("Stage 5 (Optimise) skipped by user flag")

    # Stages 4 & 6: Temporal consistency & SVG validation report
    t0 = time.perf_counter()
    val_report = validate_pipeline_output(output_dir)
    logger.info("Stage 4/6 (Validate) finished in %.2fs", time.perf_counter() - t0)

    # Visual previews (SVG preview GIF + contact sheets)
    t0 = time.perf_counter()
    preview_info = generate_previews_and_sheets(output_dir)
    logger.info("Previews finished in %.2fs", time.perf_counter() - t0)

    summary = val_report["summary"]
    elapsed = time.perf_counter() - t_start
    logger.info(
        "Pipeline completed in %.2fs | Extracted=%d | Segmented=%d | Validated SVGs=%d (%.2f%%) | Mean IoU=%s",
        elapsed,
        manifest["extracted_frame_count"],
        seg_summary["segmented_frames"],
        summary["svg_validated_success_count"],
        summary["svg_generation_success_rate_pct"],
        summary["mean_svg_vs_segmented_iou"],
    )
    if opt_summary is not None:
        logger.info(
            "SVG bytes: %d -> %d (%.2f%% reduction)",
            opt_summary["total_bytes_before"],
            opt_summary["total_bytes_after"],
            opt_summary["overall_reduction_pct"],
        )
    logger.info("Preview GIF: %s", preview_info["preview_gif"])
    logger.info("Validation report: %s", output_dir / "validation_report.json")

    if summary["failed_frame_count"] > 0:
        logger.warning(
            "%d frame(s) flagged in validation_report.json: %s",
            summary["failed_frame_count"],
            [f["filename"] for f in summary["failed_frames"]],
        )
        return 2
    return 0


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    sys.exit(run_pipeline(args))


if __name__ == "__main__":
    main()
